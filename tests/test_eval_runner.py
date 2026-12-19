"""Tests for the eval runner's handling of driver failures (issue #135)."""

import asyncio

from eval.runner import (
    QuestionResult,
    SystemResults,
    _serialize_result,
    run_evaluation,
)
from eval.systems import DriverResponse


def _mc_result(qid="q1", correct=True, latency=10.0, tools=None):
    from eval.scoring import MCScore

    return QuestionResult(
        question_id=qid,
        question_type="mc",
        raw_response="ANSWER: A",
        tool_calls=tools if tools is not None else [{"name": "search"}],
        latency_seconds=latency,
        mc_score=MCScore(
            question_id=qid,
            expected="A" if correct else "B",
            extracted="A",
            correct=correct,
            objective="general",
        ),
    )


def _oe_result(qid="o1", latency=12.0):
    from eval.scoring import OpenEndedScore

    return QuestionResult(
        question_id=qid,
        question_type="open_ended",
        raw_response="Some answer",
        tool_calls=[],
        latency_seconds=latency,
        oe_score=OpenEndedScore(
            question_id=qid,
            correctness=4,
            correctness_max=5,
            completeness=3,
            completeness_max=5,
            citation_quality=2,
            citation_max=3,
        ),
    )


def _failed_result(qid="q2", q_type="mc"):
    return QuestionResult(
        question_id=qid,
        question_type=q_type,
        raw_response="ERROR: peer closed connection",
        tool_calls=[],
        latency_seconds=0,
        error="peer closed connection",
    )


class TestQuestionResultFailure:
    def test_failed_flag_set_when_error_present(self):
        assert _failed_result().failed is True
        assert _mc_result().failed is False

    def test_error_is_serialized(self):
        d = _serialize_result(_failed_result())
        assert d["error"] == "peer closed connection"
        assert d["raw_response"].startswith("ERROR: ")

    def test_error_omitted_when_absent(self):
        d = _serialize_result(_mc_result())
        assert "error" not in d


class TestSystemResultsExcludesFailures:
    def test_mc_results_excludes_failed(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [_mc_result(), _failed_result()]
        assert [r.question_id for r in sr.mc_results] == ["q1"]

    def test_oe_results_excludes_failed(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [_oe_result(), _failed_result(qid="o2", q_type="open_ended")]
        assert [r.question_id for r in sr.oe_results] == ["o1"]

    def test_summary_excludes_failed_from_latency_and_tools(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [
            _mc_result(qid="q1", latency=10.0, tools=[{"name": "a"}]),
            _mc_result(qid="q2", latency=20.0, tools=[{"name": "b"}]),
            _failed_result(qid="q3"),
        ]
        s = sr.summary()
        assert s["avg_latency"] == 15.0
        assert s["avg_tool_calls"] == 1.0
        assert s["failed"] == 1
        assert s["mc_total"] == 2
        assert s["mc_correct"] == 2
        assert s["mc_accuracy"] == 1.0

    def test_summary_failed_mc_does_not_count_against_accuracy(self):
        sr = SystemResults(system_name="s", config={})
        # One correct answer plus one failure: accuracy is 1/1, not 1/2.
        sr.results = [_mc_result(correct=True), _failed_result()]
        s = sr.summary()
        assert s["mc_total"] == 1
        assert s["mc_correct"] == 1
        assert s["mc_accuracy"] == 1.0
        assert s["failed"] == 1

    def test_summary_all_failed(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [_failed_result(qid=f"q{i}") for i in range(3)]
        s = sr.summary()
        assert s["failed"] == 3
        assert s["mc_total"] == 0
        assert s["mc_accuracy"] == 0.0
        assert s["avg_latency"] == 0
        assert s["avg_tool_calls"] == 0

    def test_summary_without_failures_unchanged(self):
        sr = SystemResults(system_name="s", config={})
        sr.results = [
            _mc_result(qid="q1", latency=10.0, tools=[{"name": "a"}]),
            _oe_result(qid="o1", latency=20.0),
        ]
        s = sr.summary()
        assert s["failed"] == 0
        assert s["avg_latency"] == 15.0
        assert s["avg_tool_calls"] == 0.5
        assert s["mc_total"] == 1
        assert s["oe_total"] == 1


class TestRunEvaluationDriverFailure:
    def _make_drivers(self):
        class FailingDriver:
            model = "test-model"

            async def ask(self, question: str) -> DriverResponse:
                raise RuntimeError("boom")

        class WorkingDriver:
            model = "test-model"

            async def ask(self, question: str) -> DriverResponse:
                return DriverResponse(text="ANSWER: A", latency_seconds=5.0)

        return {"failing": FailingDriver(), "working": WorkingDriver()}

    def test_failing_driver_produces_error_result_excluded_from_stats(self, monkeypatch):
        questions = [
            {
                "id": "q1",
                "type": "mc",
                "text": "What?",
                "choices": {"A": "x"},
                "correct": "A",
            },
            {
                "id": "q2",
                "type": "mc",
                "text": "Where?",
                "choices": {"A": "y"},
                "correct": "A",
            },
        ]
        drivers = self._make_drivers()
        monkeypatch.setattr(
            "eval.runner.get_driver", lambda name, *a, **kw: drivers[name]
        )
        output = asyncio.run(
            run_evaluation(
                systems=list(drivers.keys()), questions=questions, domain_id="d"
            )
        )
        systems = output["systems"]

        failing = systems["failing"]
        assert failing["summary"]["failed"] == 2
        assert failing["summary"]["mc_total"] == 0
        assert failing["summary"]["avg_latency"] == 0
        for r in failing["results"]:
            assert r["error"] == "boom"
            assert r["raw_response"].startswith("ERROR: ")
            assert "mc_score" not in r

        working = systems["working"]
        assert working["summary"]["failed"] == 0
        assert working["summary"]["mc_total"] == 2
        assert working["summary"]["avg_latency"] == 5.0
        assert all("error" not in r for r in working["results"])
