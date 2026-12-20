"""Tests for the eval pipeline's reliability guarantees.

Covers input-schema enforcement, bounded concurrency, retry with backoff,
configurable driver timeouts, and consumer-side validation of result documents.
"""

import asyncio
import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from eval.report import ResultsValidationError, generate_report, validate_results
from eval.runner import (
    QuestionValidationError,
    ask_with_retry,
    load_questions,
    run_evaluation,
    validate_question,
)
from eval.scoring import (
    DEFAULT_JUDGE_TIMEOUT_SECONDS,
    _resolve_timeout as judge_timeout,
)
from eval.systems import (
    DEFAULT_DRIVER_TIMEOUT_SECONDS,
    ClaudeCodeDriver,
    DriverResponse,
    ExpertServiceDriver,
    _resolve_timeout as driver_timeout,
)


def _mc_question(**overrides):
    question = {
        "id": "q1",
        "type": "mc",
        "text": "What is 2+2?",
        "choices": {"a": "3", "b": "4"},
        "correct": "b",
        "objective": "arithmetic",
    }
    question.update(overrides)
    return question


def _oe_question(**overrides):
    question = {
        "id": "oe1",
        "type": "open_ended",
        "text": "Explain the retrieval pipeline.",
        "rubric": {
            "correctness": "Mentions FTS and vector search",
            "completeness": "Covers indexing and query path",
            "key_facts": ["pgvector"],
            "max_score": 10,
        },
    }
    question.update(overrides)
    return question


# ---------------------------------------------------------------------------
# Input schema: validate_question / load_questions
# ---------------------------------------------------------------------------


class TestValidateQuestion:
    def test_valid_mc_passes(self):
        validate_question(_mc_question())

    def test_valid_oe_passes(self):
        validate_question(_oe_question())

    def test_missing_id_raises(self):
        q = _mc_question()
        del q["id"]
        with pytest.raises(QuestionValidationError, match="'id'"):
            validate_question(q)

    def test_empty_id_raises(self):
        with pytest.raises(QuestionValidationError, match="'id'"):
            validate_question(_mc_question(id="  "))

    def test_missing_text_raises(self):
        q = _mc_question()
        del q["text"]
        with pytest.raises(QuestionValidationError, match="'text'"):
            validate_question(q)

    def test_empty_text_raises(self):
        with pytest.raises(QuestionValidationError, match="'text'"):
            validate_question(_mc_question(text=""))

    def test_missing_choices_raises(self):
        q = _mc_question()
        del q["choices"]
        with pytest.raises(QuestionValidationError, match="'choices'"):
            validate_question(q)

    def test_empty_choices_raises(self):
        with pytest.raises(QuestionValidationError, match="'choices'"):
            validate_question(_mc_question(choices={}))

    def test_blank_choice_text_raises(self):
        with pytest.raises(QuestionValidationError, match="choice"):
            validate_question(_mc_question(choices={"a": "   ", "b": "4"}))

    def test_missing_correct_raises(self):
        q = _mc_question()
        del q["correct"]
        with pytest.raises(QuestionValidationError, match="'correct'"):
            validate_question(q)

    def test_correct_not_in_choices_raises(self):
        with pytest.raises(QuestionValidationError, match="'correct'"):
            validate_question(_mc_question(correct="z"))

    def test_blank_correct_raises(self):
        with pytest.raises(QuestionValidationError, match="'correct'"):
            validate_question(_mc_question(correct=""))

    def test_missing_rubric_raises(self):
        q = _oe_question()
        del q["rubric"]
        with pytest.raises(QuestionValidationError, match="'rubric'"):
            validate_question(q)

    def test_missing_rubric_criteria_raise(self):
        q = _oe_question()
        del q["rubric"]["completeness"]
        with pytest.raises(QuestionValidationError, match="completeness"):
            validate_question(q)

    def test_non_positive_max_score_raises(self):
        q = _oe_question()
        q["rubric"]["max_score"] = 0
        with pytest.raises(QuestionValidationError, match="max_score"):
            validate_question(q)

    def test_unknown_type_raises(self):
        with pytest.raises(QuestionValidationError, match="unknown type"):
            validate_question(_mc_question(type="essay"))

    def test_non_dict_raises(self):
        with pytest.raises(QuestionValidationError, match="not an object"):
            validate_question(["not", "a", "dict"])


class TestLoadQuestions:
    def _write(self, tmp_path: Path, name: str, payload) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(payload))
        return path

    def test_loads_and_tags_types(self, tmp_path):
        mc = self._write(tmp_path, "mc.json", {"questions": [_mc_question()]})
        oe = self._write(tmp_path, "oe.json", {"questions": [_oe_question()]})
        loaded = load_questions(mc, oe)
        assert [q["type"] for q in loaded] == ["mc", "open_ended"]

    def test_missing_files_are_skipped(self):
        assert load_questions(None, None) == []
        assert load_questions(Path("/nonexistent/mc.json"), None) == []

    def test_invalid_question_raises(self, tmp_path):
        bad = dict(_mc_question())
        del bad["choices"]
        path = self._write(tmp_path, "mc.json", {"questions": [bad]})
        with pytest.raises(QuestionValidationError, match="mc.json#1"):
            load_questions(path, None)

    def test_non_list_questions_raises(self, tmp_path):
        path = self._write(tmp_path, "mc.json", {"questions": {"a": "b"}})
        with pytest.raises(QuestionValidationError, match="must be a list"):
            load_questions(path, None)

    def test_non_object_question_raises(self, tmp_path):
        path = self._write(tmp_path, "mc.json", {"questions": ["nope"]})
        with pytest.raises(QuestionValidationError, match="not an object"):
            load_questions(path, None)

    def test_oe_validation_applies(self, tmp_path):
        oe = self._write(
            tmp_path, "oe.json", {"questions": [_oe_question(rubric="not-a-dict")]}
        )
        with pytest.raises(QuestionValidationError, match="'rubric'"):
            load_questions(None, oe)


# ---------------------------------------------------------------------------
# Retry with backoff
# ---------------------------------------------------------------------------


class FlakyDriver:
    """Fails N times before succeeding."""

    model = "stub-model"

    def __init__(self, failures=1, delay=0.0):
        self.failures = failures
        self.delay = delay
        self.calls = 0

    async def ask(self, question: str) -> DriverResponse:
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.calls <= self.failures:
            raise RuntimeError(f"boom {self.calls}")
        return DriverResponse(text="ANSWER: b", latency_seconds=0.01)


class AlwaysFailsDriver:
    model = "stub-model"

    def __init__(self):
        self.calls = 0

    async def ask(self, question: str) -> DriverResponse:
        self.calls += 1
        raise RuntimeError("always fails")


class TestAskWithRetry:
    def test_retries_until_success(self):
        driver = FlakyDriver(failures=2)
        response = asyncio.run(
            ask_with_retry(driver, "q", max_attempts=3, backoff_seconds=0)
        )
        assert driver.calls == 3
        assert response.attempts == 3

    def test_succeeds_first_try(self):
        driver = FlakyDriver(failures=0)
        response = asyncio.run(
            ask_with_retry(driver, "q", max_attempts=3, backoff_seconds=0)
        )
        assert driver.calls == 1
        assert response.attempts == 1

    def test_raises_after_max_attempts(self):
        driver = AlwaysFailsDriver()
        with pytest.raises(RuntimeError, match="always fails"):
            asyncio.run(ask_with_retry(driver, "q", max_attempts=2, backoff_seconds=0))
        assert driver.calls == 2

    def test_backoff_sleeps_between_attempts(self):
        driver = FlakyDriver(failures=1)
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        with patch("eval.runner.asyncio.sleep", fake_sleep):
            asyncio.run(ask_with_retry(driver, "q", max_attempts=2, backoff_seconds=1.5))
        assert sleeps == [1.5]


# ---------------------------------------------------------------------------
# Bounded concurrency in run_evaluation
# ---------------------------------------------------------------------------


async def _run_eval(questions, driver, **kwargs):
    kwargs.setdefault("concurrency", 1)
    kwargs.setdefault("max_attempts", 1)
    kwargs.setdefault("retry_backoff_seconds", 0)
    with patch("eval.runner.get_driver", return_value=driver):
        return await run_evaluation(
            systems=["expert-service-gemini"], questions=questions, domain_id="d", **kwargs
        )


class TestRunEvaluationConcurrency:
    def test_questions_run_concurrently(self):
        driver = FlakyDriver(failures=0, delay=0.15)
        questions = [_mc_question(id=f"q{i}") for i in range(4)]

        t0 = time.monotonic()
        results = asyncio.run(_run_eval(questions, driver, concurrency=4))
        elapsed = time.monotonic() - t0

        # 4 x 0.15s serially would be ~0.6s; concurrently it is well under that.
        assert elapsed < 0.55
        assert driver.calls == 4
        assert len(results["systems"]["expert-service-gemini"]["results"]) == 4

    def test_concurrency_is_bounded(self):
        active = []
        peak = []

        class TrackingDriver:
            model = "stub-model"

            async def ask(self, question: str) -> DriverResponse:
                active.append(1)
                peak.append(len(active))
                await asyncio.sleep(0.02)
                active.pop()
                return DriverResponse(text="ANSWER: a", latency_seconds=0.02)

        questions = [_mc_question(id=f"q{i}") for i in range(6)]
        asyncio.run(_run_eval(questions, TrackingDriver(), concurrency=2))
        assert peak and max(peak) <= 2

    def test_failed_question_is_retried_and_recorded(self):
        driver = FlakyDriver(failures=1)
        results = asyncio.run(
            _run_eval([_mc_question()], driver, max_attempts=2)
        )
        assert driver.calls == 2
        serialized = results["systems"]["expert-service-gemini"]["results"][0]
        assert serialized["attempts"] == 2
        assert serialized["mc_score"]["correct"] is True

    def test_error_result_records_attempt_count(self):
        driver = AlwaysFailsDriver()
        results = asyncio.run(
            _run_eval([_mc_question()], driver, max_attempts=3)
        )
        assert driver.calls == 3
        serialized = results["systems"]["expert-service-gemini"]["results"][0]
        assert serialized["raw_response"].startswith("ERROR: ")
        assert serialized["attempts"] == 3

    def test_unexpected_failure_is_isolated_per_question(self):
        class ExplodingScorer:
            model = "stub-model"
            calls = 0

            async def ask(self, question: str) -> DriverResponse:
                ExplodingScorer.calls += 1
                if ExplodingScorer.calls == 1:
                    raise RuntimeError("unexpected")
                return DriverResponse(text="ANSWER: b", latency_seconds=0.01)

        results = asyncio.run(
            _run_eval(
                [_mc_question(id="a"), _mc_question(id="b")],
                ExplodingScorer(),
                concurrency=2,
                max_attempts=1,
            )
        )
        by_id = {
            r["question_id"]: r
            for r in results["systems"]["expert-service-gemini"]["results"]
        }
        assert set(by_id) == {"a", "b"}
        assert by_id["a"]["raw_response"].startswith("ERROR: ")
        assert by_id["b"]["mc_score"]["correct"] is True

    def test_open_ended_question_judged(self):
        from eval.scoring import OpenEndedScore

        class StubDriver:
            model = "stub-model"

            async def ask(self, question: str) -> DriverResponse:
                return DriverResponse(text="A thorough answer.", latency_seconds=0.01)

        async def stub_judge(q, text):
            return OpenEndedScore(
                question_id="oe1",
                correctness=5,
                correctness_max=10,
                completeness=6,
                completeness_max=10,
                citation_quality=2,
            )

        with patch("eval.runner.judge_open_ended", new=stub_judge):
            results = asyncio.run(_run_eval([_oe_question()], StubDriver()))

        serialized = results["systems"]["expert-service-gemini"]["results"][0]
        assert serialized["question_type"] == "open_ended"
        assert "oe_score" in serialized
        assert results["systems"]["expert-service-gemini"]["summary"]["oe_total"] == 1


# ---------------------------------------------------------------------------
# Configurable timeouts
# ---------------------------------------------------------------------------


class TestDriverTimeouts:
    def test_default_timeout(self):
        assert DEFAULT_DRIVER_TIMEOUT_SECONDS == 300.0
        assert ClaudeCodeDriver(cwd=".").timeout_seconds == 300.0
        assert ExpertServiceDriver("http://x", "d", "m").timeout_seconds == 300.0

    def test_explicit_timeout_is_used(self):
        assert ClaudeCodeDriver(cwd=".", timeout_seconds=12.5).timeout_seconds == 12.5
        assert ExpertServiceDriver("http://x", "d", "m", 7.5).timeout_seconds == 7.5

    def test_env_var_overrides_default(self, monkeypatch):
        monkeypatch.setenv("EVAL_DRIVER_TIMEOUT_SECONDS", "42")
        assert ClaudeCodeDriver(cwd=".").timeout_seconds == 42.0
        assert ExpertServiceDriver("http://x", "d", "m").timeout_seconds == 42.0

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        for bad in ("abc", "-5", "0", "nan", "inf", "  "):
            monkeypatch.setenv("EVAL_DRIVER_TIMEOUT_SECONDS", bad)
            assert ClaudeCodeDriver(cwd=".").timeout_seconds == 300.0

    def test_resolve_timeout_helper(self, monkeypatch):
        monkeypatch.delenv("EVAL_DRIVER_TIMEOUT_SECONDS", raising=False)
        assert driver_timeout({}, 300.0) == 300.0
        assert driver_timeout({"EVAL_DRIVER_TIMEOUT_SECONDS": "10"}, 300.0) == 10.0
        assert driver_timeout({"EVAL_DRIVER_TIMEOUT_SECONDS": "junk"}, 300.0) == 300.0

    def test_drivers_accept_independent_timeouts(self, monkeypatch):
        monkeypatch.delenv("EVAL_DRIVER_TIMEOUT_SECONDS", raising=False)
        assert ClaudeCodeDriver(cwd=".", timeout_seconds=30).timeout_seconds == 30.0
        assert ExpertServiceDriver("http://x", "d", "m", 60).timeout_seconds == 60.0


class TestJudgeTimeout:
    def test_default_timeout(self):
        assert DEFAULT_JUDGE_TIMEOUT_SECONDS == 120

    def test_env_var_overrides(self, monkeypatch):
        monkeypatch.setenv("EVAL_JUDGE_TIMEOUT_SECONDS", "45")
        assert judge_timeout(os.environ, 120) == 45.0

    def test_invalid_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("EVAL_JUDGE_TIMEOUT_SECONDS", "nope")
        assert judge_timeout(os.environ, 120) == 120


# ---------------------------------------------------------------------------
# Consumer-side results validation (eval/report.py)
# ---------------------------------------------------------------------------


def _results_doc(**overrides):
    doc = {
        "metadata": {
            "started_at": "2026-12-20T00:00:00+00:00",
            "completed_at": "2026-12-20T00:01:00+00:00",
            "question_count": 1,
            "systems": ["expert-service-gemini"],
        },
        "systems": {
            "expert-service-gemini": {
                "config": {"type": "expert-service-gemini", "model": "gemini-2.5-pro"},
                "summary": {
                    "mc_correct": 1,
                    "mc_total": 1,
                    "mc_accuracy": 1.0,
                    "oe_avg_normalized": 0.0,
                    "oe_total": 0,
                    "avg_latency": 1.2,
                    "avg_tool_calls": 0.0,
                },
                "results": [
                    {
                        "question_id": "q1",
                        "question_type": "mc",
                        "raw_response": "ANSWER: b",
                        "tool_calls": [],
                        "latency_seconds": 1.2,
                        "attempts": 1,
                        "mc_score": {
                            "question_id": "q1",
                            "expected": "b",
                            "extracted": "b",
                            "correct": True,
                            "objective": "arithmetic",
                        },
                    }
                ],
            }
        },
    }
    doc.update(overrides)
    return doc


class TestValidateResults:
    def test_valid_document_passes(self):
        validate_results(_results_doc())

    def test_non_dict_raises(self):
        with pytest.raises(ResultsValidationError, match="must be an object"):
            validate_results(["nope"])

    def test_missing_metadata_raises(self):
        doc = _results_doc()
        del doc["metadata"]
        with pytest.raises(ResultsValidationError, match="'metadata'"):
            validate_results(doc)

    def test_missing_metadata_fields_raise(self):
        for key in ("started_at", "completed_at", "question_count", "systems"):
            doc = _results_doc()
            del doc["metadata"][key]
            with pytest.raises(ResultsValidationError, match=key):
                validate_results(doc)

    def test_missing_systems_raises(self):
        doc = _results_doc()
        del doc["systems"]
        with pytest.raises(ResultsValidationError, match="'systems'"):
            validate_results(doc)

    def test_empty_systems_raises(self):
        with pytest.raises(ResultsValidationError, match="non-empty"):
            validate_results(_results_doc(systems={}))

    def test_missing_system_fields_raise(self):
        for key in ("config", "summary", "results"):
            doc = _results_doc()
            del doc["systems"]["expert-service-gemini"][key]
            with pytest.raises(ResultsValidationError, match=key):
                validate_results(doc)

    def test_missing_summary_fields_raise(self):
        for key in ("mc_correct", "mc_total", "mc_accuracy", "oe_avg_normalized", "oe_total"):
            doc = _results_doc()
            del doc["systems"]["expert-service-gemini"]["summary"][key]
            with pytest.raises(ResultsValidationError, match=key):
                validate_results(doc)

    def test_missing_result_fields_raise(self):
        for key in ("question_id", "question_type", "raw_response", "tool_calls",
                    "latency_seconds", "attempts"):
            doc = _results_doc()
            del doc["systems"]["expert-service-gemini"]["results"][0][key]
            with pytest.raises(ResultsValidationError, match=key):
                validate_results(doc)

    def test_bad_question_type_raises(self):
        doc = _results_doc()
        doc["systems"]["expert-service-gemini"]["results"][0]["question_type"] = "essay"
        with pytest.raises(ResultsValidationError, match="question_type"):
            validate_results(doc)

    def test_negative_latency_raises(self):
        doc = _results_doc()
        doc["systems"]["expert-service-gemini"]["results"][0]["latency_seconds"] = -1
        with pytest.raises(ResultsValidationError, match="latency_seconds"):
            validate_results(doc)

    def test_zero_attempts_raises(self):
        doc = _results_doc()
        doc["systems"]["expert-service-gemini"]["results"][0]["attempts"] = 0
        with pytest.raises(ResultsValidationError, match="attempts"):
            validate_results(doc)

    def test_generate_report_validates_input(self):
        with pytest.raises(ResultsValidationError):
            generate_report({"metadata": {}})


class TestReportEndToEnd:
    def test_report_from_runner_output(self):
        class StubDriver:
            model = "stub-model"

            async def ask(self, question: str) -> DriverResponse:
                return DriverResponse(text="ANSWER: b", latency_seconds=0.01)

        results = asyncio.run(_run_eval([_mc_question()], StubDriver()))
        validate_results(results)
        report = generate_report(results)
        assert "Retrieval System Evaluation Report" in report
        assert "expert-service-gemini" in report
        assert "1/1" in report
