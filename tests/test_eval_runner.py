"""Tests for the eval runner's failure reporting (issue #137).

A transport failure must be recorded out-of-band (an `error` field) and must
not be counted as a wrong answer in the summary metrics.
"""

import asyncio
import json

import pytest

from eval.runner import (
    MAX_ASK_ATTEMPTS,
    QuestionResult,
    SystemResults,
    _serialize_result,
    ask_with_retry,
    run_evaluation,
)
from eval.scoring import MCScore
from eval.systems import DriverResponse

QUESTION = {
    "id": "Q1",
    "text": "What protocol does automation mesh use?",
    "type": "mc",
    "choices": {"a": "WireGuard", "b": "Receptor", "c": "Flannel", "d": "Calico"},
    "correct": "b",
}


class _FailingDriver:
    model = "test-model"

    def __init__(self, fail_times=0, text="ANSWER: b"):
        self.fail_times = fail_times
        self.calls = 0
        self.text = text

    async def ask(self, question):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("connection reset by peer")
        return DriverResponse(text=self.text, tool_calls=[], latency_seconds=1.0)


class _AlwaysFailingDriver:
    model = "test-model"

    def __init__(self):
        self.calls = 0

    async def ask(self, question):
        self.calls += 1
        raise TimeoutError("timed out")


# --- ask_with_retry -------------------------------------------------------


def test_ask_with_retry_succeeds_first_try():
    driver = _FailingDriver(fail_times=0)
    response, error = asyncio.run(ask_with_retry(driver, "q"))
    assert error is None
    assert response is not None
    assert response.text == "ANSWER: b"
    assert driver.calls == 1


def test_ask_with_retry_recovers_from_transient_failure():
    driver = _FailingDriver(fail_times=2)
    response, error = asyncio.run(ask_with_retry(driver, "q"))
    assert error is None
    assert response is not None
    assert driver.calls == 3


def test_ask_with_retry_gives_up_after_max_attempts():
    driver = _AlwaysFailingDriver()
    response, error = asyncio.run(ask_with_retry(driver, "q"))
    assert response is None
    assert error is not None
    assert "TimeoutError" in error
    assert "timed out" in error
    assert driver.calls == MAX_ASK_ATTEMPTS


def test_ask_with_retry_returns_exactly_one_of_response_or_error():
    ok, err = asyncio.run(ask_with_retry(_FailingDriver(), "q"))
    assert (ok is None) != (err is None)

    ok, err = asyncio.run(ask_with_retry(_AlwaysFailingDriver(), "q"))
    assert (ok is None) != (err is None)


# --- summary / serialization ---------------------------------------------


def _mc_result(qid, extracted=None, correct=False, error=None):
    return QuestionResult(
        question_id=qid,
        question_type="mc",
        raw_response="",
        tool_calls=[],
        latency_seconds=0,
        mc_score=None if error else MCScore(
            question_id=qid, expected="b", extracted=extracted, correct=correct
        ),
        error=error,
    )


def test_summary_separates_errors_from_wrong_answers():
    sr = SystemResults(system_name="test", config={})
    sr.results = [
        _mc_result("Q1", extracted="b", correct=True),
        _mc_result("Q2", extracted="a", correct=False),
        _mc_result("Q3", extracted=None, correct=False),
        _mc_result("Q4", error="TimeoutError: timed out"),
    ]

    s = sr.summary()

    # Accuracy is computed over scored results only: 1 correct of 3 scored.
    assert s["mc_correct"] == 1
    assert s["mc_total"] == 3
    assert s["mc_accuracy"] == round(1 / 3, 4)
    # The transport failure is reported separately, never as a wrong answer.
    assert s["mc_failed"] == 1
    assert s["errors"] == 1
    # A response with no extractable letter is its own bucket too.
    assert s["mc_unanswered"] == 1


def test_summary_all_asks_failed_is_not_reported_as_zero_accuracy():
    sr = SystemResults(system_name="test", config={})
    sr.results = [_mc_result("Q1", error="RuntimeError: boom")]

    s = sr.summary()
    assert s["mc_total"] == 0
    assert s["mc_failed"] == 1
    assert s["errors"] == 1
    # No scored results at all: the run is a failure, not a 0% score.
    assert s["mc_accuracy"] == 0.0
    assert s["avg_latency"] == 0
    assert s["avg_tool_calls"] == 0


def test_failed_ask_excluded_from_latency_average():
    sr = SystemResults(system_name="test", config={})
    ok = _mc_result("Q1", extracted="b", correct=True)
    ok.latency_seconds = 10.0
    failed = _mc_result("Q2", error="RuntimeError: boom")
    sr.results = [ok, failed]

    s = sr.summary()
    assert s["avg_latency"] == 10.0


def test_serialize_result_emits_error_field():
    d = _serialize_result(_mc_result("Q1", error="TimeoutError: timed out"))
    assert d["error"] == "TimeoutError: timed out"
    assert d["attempts"] == 1
    assert "mc_score" not in d


def test_serialize_result_successful_asks_have_no_error_key():
    d = _serialize_result(_mc_result("Q1", extracted="b", correct=True))
    assert "error" not in d
    assert d["mc_score"]["extracted"] == "b"
    assert d["mc_score"]["correct"] is True


def test_serialize_result_unanswered_is_distinguishable_from_wrong():
    unanswered = _serialize_result(_mc_result("Q1", extracted=None, correct=False))
    wrong = _serialize_result(_mc_result("Q1", extracted="a", correct=False))
    assert unanswered["mc_score"]["extracted"] is None
    assert wrong["mc_score"]["extracted"] == "a"
    assert json.dumps(unanswered) != json.dumps(wrong)


def test_failed_ask_serializes_to_json():
    d = _serialize_result(_mc_result("Q1", error="TimeoutError: timed out"))
    assert json.loads(json.dumps(d))["error"] == "TimeoutError: timed out"


# --- end-to-end runner behaviour -----------------------------------------


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    """Keep retry backoff from making the test suite slow."""

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr("asyncio.sleep", _noop)


@pytest.fixture
def fake_driver(monkeypatch):
    def _make(driver):
        monkeypatch.setattr("eval.runner.get_driver", lambda *a, **k: driver)
        return driver

    return _make


def test_run_evaluation_records_transport_failure_out_of_band(fake_driver, capsys):
    fake_driver(_AlwaysFailingDriver())

    output = asyncio.run(
        run_evaluation(
            systems=["expert-service-gemini"],
            questions=[QUESTION],
            domain_id="d",
            base_url="http://localhost:8000",
        )
    )

    results = output["systems"]["expert-service-gemini"]["results"]
    assert len(results) == 1
    r = results[0]
    # Failure is signalled by an explicit error field, not in-band text.
    assert r["error"] is not None
    assert "timed out" in r["error"]
    assert r["attempts"] == MAX_ASK_ATTEMPTS
    assert "mc_score" not in r
    # The stderr log says ERROR rather than WRONG.
    assert "ERROR" in capsys.readouterr().err

    summary = output["systems"]["expert-service-gemini"]["summary"]
    assert summary["errors"] == 1
    assert summary["mc_failed"] == 1
    assert summary["mc_total"] == 0


def test_run_evaluation_translates_extraction_failure_into_unanswered(fake_driver):
    fake_driver(_FailingDriver(text="I could not find anything about that."))

    output = asyncio.run(
        run_evaluation(
            systems=["expert-service-gemini"],
            questions=[QUESTION],
            domain_id="d",
            base_url="http://localhost:8000",
        )
    )

    results = output["systems"]["expert-service-gemini"]["results"]
    assert len(results) == 1
    r = results[0]
    assert "error" not in r
    assert r["mc_score"]["extracted"] is None
    assert r["mc_score"]["correct"] is False

    summary = output["systems"]["expert-service-gemini"]["summary"]
    assert summary["errors"] == 0
    assert summary["mc_unanswered"] == 1
    assert summary["mc_total"] == 1


def test_run_evaluation_retry_then_success_is_not_an_error(fake_driver):
    driver = fake_driver(_FailingDriver(fail_times=2))

    output = asyncio.run(
        run_evaluation(
            systems=["expert-service-gemini"],
            questions=[QUESTION],
            domain_id="d",
            base_url="http://localhost:8000",
        )
    )

    assert driver.calls == MAX_ASK_ATTEMPTS
    results = output["systems"]["expert-service-gemini"]["results"]
    assert len(results) == 1
    assert "error" not in results[0]
    assert results[0]["mc_score"]["correct"] is True

    summary = output["systems"]["expert-service-gemini"]["summary"]
    assert summary["errors"] == 0
    assert summary["mc_accuracy"] == 1.0
