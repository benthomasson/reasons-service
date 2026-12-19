"""Tests for eval failure tagging and retry behavior (issue #101).

A zero score must be distinguishable between three cases:
  1. transport failure (the system under test never answered)
  2. a genuinely wrong answer
  3. eval-infrastructure failure (the judge could not be parsed)
"""

import asyncio
from unittest.mock import patch

import pytest

import eval.runner as runner
from eval.runner import (
    QuestionResult,
    SystemResults,
    _serialize_result,
    run_evaluation,
    with_retry,
)
from eval.scoring import JudgeError, OpenEndedScore, judge_open_ended, score_mc
from eval.systems import DriverResponse


MC_QUESTION = {
    "id": "q1",
    "type": "mc",
    "text": "What is the answer?",
    "choices": {"a": "one", "b": "two"},
    "correct": "b",
    "objective": "basics",
}

OE_QUESTION = {
    "id": "oe1",
    "type": "open_ended",
    "text": "Explain the thing.",
    "rubric": {"correctness": "x", "completeness": "y", "key_facts": [], "max_score": 10},
}


class FlakyDriver:
    """Fails the first N calls, then succeeds."""

    model = "fake"

    def __init__(self, failures_before_success=1):
        self.calls = 0
        self.failures_before_success = failures_before_success

    async def ask(self, question):
        self.calls += 1
        if self.calls <= self.failures_before_success:
            raise ConnectionError("connection refused")
        return DriverResponse(text="ANSWER: b", latency_seconds=0.1)


class BrokenDriver:
    """Always fails."""

    model = "fake"
    calls = 0

    async def ask(self, question):
        self.calls += 1
        raise ConnectionError("connection refused")


class OkDriver:
    """Always answers."""

    model = "fake"

    def __init__(self, text="ANSWER: b"):
        self.text = text

    async def ask(self, question):
        return DriverResponse(text=self.text, latency_seconds=0.1)


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(attempt):
    """Instantaneous backoff for tests."""


@pytest.fixture(autouse=True)
def no_backoff():
    """Make retries instantaneous during tests."""
    with patch.object(runner, "_backoff_sleep", new=_no_sleep):
        yield


def _run_eval(questions, driver, judge=None):
    """Run a one-system evaluation with a fake driver (and optional judge)."""
    with patch.object(runner, "get_driver", return_value=driver):
        if judge is not None:
            with patch.object(runner, "judge_open_ended", new=judge):
                return _run(
                    run_evaluation(
                        systems=["claude-code"],
                        questions=questions,
                        domain_id="d",
                    )
                )
        return _run(
            run_evaluation(
                systems=["claude-code"],
                questions=questions,
                domain_id="d",
            )
        )


def test_transport_failure_is_tagged_not_scored():
    """A failed driver.ask must produce an error entry, not a wrong answer."""
    output = _run_eval([MC_QUESTION], BrokenDriver())
    results = output["systems"]["claude-code"]["results"]
    assert len(results) == 1
    r = results[0]
    assert r["failure_mode"] == "transport_error"
    assert r["error"] == "connection refused"
    assert "mc_score" not in r  # not scored as a wrong answer
    s = output["systems"]["claude-code"]["summary"]
    assert s["transport_errors"] == 1
    assert s["judge_errors"] == 0


def test_transport_failure_is_retried():
    """A transient failure is retried and eventually succeeds."""
    driver = FlakyDriver(failures_before_success=2)
    output = _run_eval([MC_QUESTION], driver)
    assert driver.calls == 3  # 2 failures + 1 success
    r = output["systems"]["claude-code"]["results"][0]
    assert r["failure_mode"] is None
    assert r["mc_score"]["correct"] is True
    assert output["systems"]["claude-code"]["summary"]["transport_errors"] == 0


def test_transport_failure_exhausts_retries():
    """A permanently broken driver is attempted MAX_ATTEMPTS times, then tagged."""
    driver = BrokenDriver()
    _run_eval([MC_QUESTION], driver)
    assert driver.calls == runner.MAX_ATTEMPTS


def test_judge_failure_is_tagged_distinctly():
    """A judge parse failure must not masquerade as a zero score."""

    async def bad_judge(question, response):
        raise JudgeError("unparseable")

    output = _run_eval([OE_QUESTION], OkDriver("some answer"), judge=bad_judge)
    r = output["systems"]["claude-code"]["results"][0]
    assert r["failure_mode"] == "judge_error"
    assert r["error"] == "unparseable"
    assert "oe_score" not in r
    s = output["systems"]["claude-code"]["summary"]
    assert s["judge_errors"] == 1
    assert s["transport_errors"] == 0
    assert s["oe_avg_normalized"] == 0.0


def test_genuine_wrong_answer_is_not_tagged():
    """A wrong answer has no failure_mode and keeps its score."""
    output = _run_eval([MC_QUESTION], OkDriver("ANSWER: a"))
    r = output["systems"]["claude-code"]["results"][0]
    assert r["failure_mode"] is None
    assert r["mc_score"]["correct"] is False
    s = output["systems"]["claude-code"]["summary"]
    assert s["transport_errors"] == 0 and s["judge_errors"] == 0
    assert s["mc_correct"] == 0


def test_zero_score_is_still_a_real_score():
    """A well-formed all-zero judge output is a valid score, not an error."""

    async def zero_judge(question, response):
        return OpenEndedScore(
            question_id=question["id"],
            correctness=0,
            correctness_max=10,
            completeness=0,
            completeness_max=10,
            citation_quality=0,
        )

    output = _run_eval([OE_QUESTION], OkDriver("bad answer"), judge=zero_judge)
    r = output["systems"]["claude-code"]["results"][0]
    assert r["failure_mode"] is None
    assert r["oe_score"]["correctness"] == 0
    assert output["systems"]["claude-code"]["summary"]["judge_errors"] == 0


def test_with_retry_gives_up_after_max_attempts():
    calls = []

    async def always_fail():
        calls.append(1)
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError, match="nope"):
        _run(with_retry(always_fail, attempts=3))
    assert len(calls) == 3


def test_with_retry_succeeds_on_first_attempt():
    calls = []

    async def ok():
        calls.append(1)
        return "value"

    assert _run(with_retry(ok, attempts=3)) == "value"
    assert len(calls) == 1


def test_serialize_result_includes_error_fields():
    r = QuestionResult(
        question_id="q1",
        question_type="mc",
        raw_response="",
        tool_calls=[],
        latency_seconds=0,
        error="boom",
        failure_mode="transport_error",
    )
    d = _serialize_result(r)
    assert d["error"] == "boom"
    assert d["failure_mode"] == "transport_error"


def test_serialize_result_omits_error_fields_when_clean():
    r = QuestionResult(
        question_id="q1",
        question_type="mc",
        raw_response="ANSWER: b",
        tool_calls=[],
        latency_seconds=1.0,
    )
    d = _serialize_result(r)
    assert "error" not in d
    assert "failure_mode" not in d


def test_summary_counts_failure_modes():
    sr = SystemResults(system_name="x", config={})
    sr.results.append(
        QuestionResult(
            question_id="q1",
            question_type="mc",
            raw_response="",
            tool_calls=[],
            latency_seconds=0,
            failure_mode="transport_error",
        )
    )
    sr.results.append(
        QuestionResult(
            question_id="q2",
            question_type="open_ended",
            raw_response="",
            tool_calls=[],
            latency_seconds=0,
            failure_mode="judge_error",
        )
    )
    s = sr.summary()
    assert s["transport_errors"] == 1
    assert s["judge_errors"] == 1


class _FakeProc:
    def __init__(self, stdout: bytes):
        self._stdout = stdout

    async def communicate(self):
        return self._stdout, b""


def _patch_judge_subprocess(monkeypatch, judge_text: str):
    import eval.scoring as scoring

    async def fake_exec(*args, **kwargs):
        return _FakeProc(judge_text.encode())

    async def fake_wait_for(coro, timeout):
        return await coro

    monkeypatch.setattr(scoring.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(scoring.asyncio, "wait_for", fake_wait_for)


def test_judge_open_ended_raises_judge_error_on_unparseable_output(monkeypatch):
    """Unparseable judge output must raise, not silently score zero."""
    _patch_judge_subprocess(monkeypatch, "garbage that does not match the format")
    with pytest.raises(JudgeError):
        _run(judge_open_ended(OE_QUESTION, "some response"))


def test_judge_open_ended_parses_wellformed_zero(monkeypatch):
    """A well-formed all-zero judge response is a legitimate zero score."""
    _patch_judge_subprocess(
        monkeypatch,
        "CORRECTNESS: 0/10 — nothing right\n"
        "COMPLETENESS: 0/10 — nothing covered\n"
        "CITATION_QUALITY: 0/3 — no citations\n",
    )
    score = _run(judge_open_ended(OE_QUESTION, "some response"))
    assert score.correctness == 0
    assert score.completeness == 0
    assert score.citation_quality == 0
    assert score.total == 0


def test_judge_open_ended_partial_output_raises(monkeypatch):
    """Partially-parsed judge output is an infrastructure failure, not a score."""
    _patch_judge_subprocess(
        monkeypatch,
        "CORRECTNESS: 5/10 — ok\nCOMPLETENESS: missing\nCITATION_QUALITY: 2/3 — ok\n",
    )
    with pytest.raises(JudgeError):
        _run(judge_open_ended(OE_QUESTION, "some response"))
