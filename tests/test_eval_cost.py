"""Tests for eval cost tracking (issue #103).

Failed or cost-less attempts must surface a sentinel cost (COST_UNKNOWN, -1.0)
rather than being silently dropped, so undercounting stays detectable in the
serialized report and the summary.
"""

import asyncio
import json

import pytest

import eval.runner as runner_mod
from eval.runner import QuestionResult, SystemResults, _serialize_result, run_evaluation
from eval.scoring import MCScore
from eval.systems import (
    COST_UNKNOWN,
    ClaudeCodeDriver,
    DriverResponse,
    is_unknown_cost,
)


def _mc_question(qid="q1"):
    return {
        "id": qid,
        "type": "mc",
        "text": "What is the answer?",
        "choices": {"a": "one", "b": "two"},
        "correct": "b",
        "objective": "test objective",
    }


class TestCostSentinel:
    def test_sentinel_is_not_zero_or_none(self):
        assert COST_UNKNOWN is not None
        assert COST_UNKNOWN != 0

    def test_is_unknown_cost(self):
        assert is_unknown_cost(COST_UNKNOWN)
        assert is_unknown_cost(None)
        assert not is_unknown_cost(0.0)
        assert not is_unknown_cost(0.0132)

    def test_driver_response_defaults_to_sentinel(self):
        r = DriverResponse(text="hello")
        assert r.cost_usd == COST_UNKNOWN


class TestClaudeCodeDriverCostExtraction:
    def _run_ask(self, driver_output_bytes):
        driver = ClaudeCodeDriver(cwd="/tmp")

        class Proc:
            async def communicate(self):
                return driver_output_bytes, b""

        async def fake_exec(*args, **kwargs):
            return Proc()

        original = asyncio.create_subprocess_exec
        asyncio.create_subprocess_exec = fake_exec
        try:
            return asyncio.run(driver.ask("question?"))
        finally:
            asyncio.create_subprocess_exec = original

    def test_missing_total_cost_usd_yields_sentinel(self):
        payload = json.dumps({"result": "ANSWER: b", "num_turns": 2}).encode()
        resp = self._run_ask(payload)
        assert resp.cost_usd == COST_UNKNOWN
        assert resp.num_turns == 2

    def test_non_json_output_yields_sentinel(self):
        resp = self._run_ask(b"this is not json at all")
        assert resp.cost_usd == COST_UNKNOWN

    def test_present_total_cost_usd_is_preserved(self):
        payload = json.dumps(
            {"result": "ANSWER: b", "total_cost_usd": 0.0132, "num_turns": 3}
        ).encode()
        resp = self._run_ask(payload)
        assert resp.cost_usd == 0.0132
        assert not is_unknown_cost(resp.cost_usd)

    def test_zero_cost_is_preserved_not_sentinel(self):
        payload = json.dumps({"result": "ANSWER: b", "total_cost_usd": 0.0}).encode()
        resp = self._run_ask(payload)
        assert resp.cost_usd == 0.0
        assert not is_unknown_cost(resp.cost_usd)


class TestFailedAttemptCost:
    def test_failure_stub_carries_sentinel_cost(self):
        """A failed driver.ask() still consumed tokens; its cost is unknown, not zero."""

        class FailingDriver:
            model = "test-model"

            async def ask(self, question):
                raise RuntimeError("boom")

        def failing_get_driver(*args, **kwargs):
            return FailingDriver()

        original = runner_mod.get_driver
        runner_mod.get_driver = failing_get_driver
        try:
            output = asyncio.run(
                run_evaluation(
                    systems=["claude-code"],
                    questions=[_mc_question()],
                    domain_id="00000000-0000-0000-0000-000000000001",
                )
            )
        finally:
            runner_mod.get_driver = original

        results = output["systems"]["claude-code"]["results"]
        assert len(results) == 1
        r = results[0]
        assert r["raw_response"].startswith("ERROR:")
        # Cost is present and sentinel-valued — the gap is detectable.
        assert r["cost_usd"] == COST_UNKNOWN
        # Summary flags the unknown-cost attempt instead of ignoring it.
        s = output["systems"]["claude-code"]["summary"]
        assert s["cost_unknown_count"] == 1
        assert s["total_cost_usd"] == 0


class TestSerializationAndSummary:
    def test_serialize_result_always_emits_cost(self):
        r = QuestionResult(
            question_id="q1",
            question_type="mc",
            raw_response="ANSWER: b",
            tool_calls=[],
            latency_seconds=1.5,
            mc_score=MCScore(question_id="q1", expected="b", extracted="b", correct=True),
        )
        d = _serialize_result(r)
        # Default cost is the sentinel, and it must appear in the output.
        assert d["cost_usd"] == COST_UNKNOWN

    def test_serialize_result_preserves_zero_cost(self):
        r = QuestionResult(
            question_id="q1",
            question_type="mc",
            raw_response="ANSWER: b",
            tool_calls=[],
            latency_seconds=1.5,
            cost_usd=0.0,
        )
        assert _serialize_result(r)["cost_usd"] == 0.0

    def test_summary_separates_known_and_unknown_costs(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [
            QuestionResult(
                question_id="q1", question_type="mc", raw_response="a",
                tool_calls=[], latency_seconds=1.0, cost_usd=0.10,
                mc_score=MCScore(question_id="q1", expected="b", extracted="b", correct=True),
            ),
            QuestionResult(
                question_id="q2", question_type="mc", raw_response="ERROR: x",
                tool_calls=[], latency_seconds=0.0, cost_usd=COST_UNKNOWN,
            ),
            QuestionResult(
                question_id="q3", question_type="mc", raw_response="c",
                tool_calls=[], latency_seconds=1.0, cost_usd=0.20,
                mc_score=MCScore(question_id="q3", expected="b", extracted="b", correct=True),
            ),
        ]
        s = sr.summary()
        # Total only counts known costs...
        assert s["total_cost_usd"] == pytest.approx(0.30)
        # ...and the unknown-cost attempts are counted separately.
        assert s["cost_unknown_count"] == 1

    def test_summary_all_unknown_costs(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [
            QuestionResult(
                question_id="q1", question_type="mc", raw_response="ERROR: x",
                tool_calls=[], latency_seconds=0.0,
            ),
        ]
        s = sr.summary()
        assert s["total_cost_usd"] == 0
        assert s["cost_unknown_count"] == 1

    def test_summary_json_serializable(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [
            QuestionResult(
                question_id="q1", question_type="mc", raw_response="a",
                tool_calls=[], latency_seconds=1.0, cost_usd=COST_UNKNOWN,
            ),
        ]
        json.dumps({"summary": sr.summary(), "results": [_serialize_result(sr.results[0])]})
