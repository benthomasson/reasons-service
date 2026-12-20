"""Tests for the evaluation pipeline's input contract and fault tolerance."""

import asyncio
import json
from pathlib import Path

import pytest

from eval.report import generate_report, validate_results
from eval.runner import (
    DEFAULT_MAX_ATTEMPTS,
    QuestionResult,
    _serialize_result,
    ask_with_retries,
    load_questions,
    run_evaluation,
)
from eval.scoring import MCScore
from eval.systems import ClaudeCodeDriver, DriverResponse, ExpertServiceDriver


def write_questions(path: Path, questions: list[dict]) -> None:
    path.write_text(json.dumps({"questions": questions}))


VALID_MC = {
    "id": "Q1",
    "text": "What is 2+2?",
    "choices": {"a": "3", "b": "4"},
    "correct": "b",
    "objective": "arithmetic",
}

VALID_OE = {
    "id": "OE1",
    "text": "Explain addition.",
    "rubric": {
        "correctness": "Adding numbers",
        "completeness": "Mention carries",
        "key_facts": ["addition is commutative"],
        "max_score": 10,
    },
}


class FakeDriver:
    """In-memory driver that can be scripted to fail N times before answering."""

    def __init__(self, failures_before_success: int = 0, response: DriverResponse | None = None):
        self.failures = failures_before_success
        self.calls = 0
        self.response = response or DriverResponse(text="ANSWER: b", latency_seconds=0.1)
        self.asked: list[str] = []
        # Attributes run_evaluation reads when building the config dict.
        self.model = "fake-model"
        self.cwd = "/tmp"

    async def ask(self, question: str) -> DriverResponse:
        self.asked.append(question)
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("transient driver failure")
        return self.response


# --- Input contract: load_questions validation ---


def test_load_questions_accepts_valid_files(tmp_path):
    mc = tmp_path / "mc.json"
    oe = tmp_path / "oe.json"
    write_questions(mc, [VALID_MC])
    write_questions(oe, [VALID_OE])

    questions = load_questions(mc, oe)

    assert [q["id"] for q in questions] == ["Q1", "OE1"]
    assert questions[0]["type"] == "mc"
    assert questions[1]["type"] == "open_ended"


def test_load_questions_rejects_missing_id(tmp_path):
    mc = tmp_path / "mc.json"
    bad = dict(VALID_MC)
    del bad["id"]
    write_questions(mc, [bad])

    with pytest.raises(ValueError, match="id"):
        load_questions(mc, None)


def test_load_questions_rejects_missing_text(tmp_path):
    mc = tmp_path / "mc.json"
    bad = dict(VALID_MC)
    del bad["text"]
    write_questions(mc, [bad])

    with pytest.raises(ValueError, match="text"):
        load_questions(mc, None)


def test_load_questions_rejects_mc_without_choices(tmp_path):
    mc = tmp_path / "mc.json"
    bad = dict(VALID_MC)
    del bad["choices"]
    write_questions(mc, [bad])

    with pytest.raises(ValueError, match="choices"):
        load_questions(mc, None)


def test_load_questions_rejects_correct_not_in_choices(tmp_path):
    mc = tmp_path / "mc.json"
    bad = {**VALID_MC, "correct": "z"}
    write_questions(mc, [bad])

    with pytest.raises(ValueError, match="choice keys"):
        load_questions(mc, None)


def test_load_questions_rejects_oe_without_rubric(tmp_path):
    oe = tmp_path / "oe.json"
    bad = {k: v for k, v in VALID_OE.items() if k != "rubric"}
    write_questions(oe, [bad])

    with pytest.raises(ValueError, match="rubric"):
        load_questions(None, oe)


def test_load_questions_rejects_duplicate_ids(tmp_path):
    mc = tmp_path / "mc.json"
    write_questions(mc, [VALID_MC, VALID_MC])

    with pytest.raises(ValueError, match="duplicate question id"):
        load_questions(mc, None)


def test_load_questions_rejects_non_string_choices(tmp_path):
    mc = tmp_path / "mc.json"
    bad = {**VALID_MC, "choices": {"a": 1, "b": "4"}}
    write_questions(mc, [bad])

    with pytest.raises(ValueError, match="letters to strings"):
        load_questions(mc, None)


# --- Fault tolerance: retries ---


@pytest.mark.asyncio
async def test_ask_with_retries_recovers_from_transient_failure():
    driver = FakeDriver(failures_before_success=2)

    response = await ask_with_retries(driver, "question", max_attempts=3, retry_delay=0)

    assert driver.calls == 3
    assert response.text == "ANSWER: b"


@pytest.mark.asyncio
async def test_ask_with_retries_raises_after_exhausting_attempts():
    driver = FakeDriver(failures_before_success=DEFAULT_MAX_ATTEMPTS + 5)

    with pytest.raises(RuntimeError, match="transient driver failure"):
        await ask_with_retries(driver, "question", max_attempts=3, retry_delay=0)

    assert driver.calls == 3


@pytest.mark.asyncio
async def test_ask_with_retries_succeeds_first_try_without_delay():
    driver = FakeDriver()

    response = await ask_with_retries(driver, "question", max_attempts=3, retry_delay=5.0)

    assert driver.calls == 1
    assert response.text == "ANSWER: b"


# --- Fault tolerance: run_evaluation orchestration ---


def _mc_questions(n: int) -> list[dict]:
    return [
        {
            "id": f"Q{i}",
            "text": f"Question {i}",
            "choices": {"a": "wrong", "b": "right"},
            "correct": "b",
            "type": "mc",
        }
        for i in range(1, n + 1)
    ]


def _patch_driver(monkeypatch, driver):
    monkeypatch.setattr("eval.runner.get_driver", lambda *a, **k: driver)


@pytest.mark.asyncio
async def test_run_evaluation_retries_driver_failures(monkeypatch):
    driver = FakeDriver(failures_before_success=2)
    _patch_driver(monkeypatch, driver)

    output = await run_evaluation(
        systems=["expert-service-gemini"],
        questions=_mc_questions(1),
        domain_id="d",
        max_attempts=3,
        retry_delay=0,
        concurrency=1,
    )

    results = output["systems"]["expert-service-gemini"]["results"]
    assert driver.calls == 3
    assert results[0]["raw_response"] == "ANSWER: b"
    assert results[0]["mc_score"]["correct"] is True


@pytest.mark.asyncio
async def test_run_evaluation_records_error_result_after_exhausted_retries(monkeypatch):
    driver = FakeDriver(failures_before_success=100)
    _patch_driver(monkeypatch, driver)

    output = await run_evaluation(
        systems=["expert-service-gemini"],
        questions=_mc_questions(1),
        domain_id="d",
        max_attempts=2,
        retry_delay=0,
        concurrency=1,
    )

    results = output["systems"]["expert-service-gemini"]["results"]
    assert driver.calls == 2
    assert results[0]["raw_response"].startswith("ERROR: ")
    assert "mc_score" not in results[0]


@pytest.mark.asyncio
async def test_run_evaluation_runs_questions_concurrently(monkeypatch):
    class SlowDriver:
        def __init__(self):
            self.in_flight = 0
            self.max_in_flight = 0
            self.model = "fake-model"
            self.cwd = "/tmp"

        async def ask(self, question: str) -> DriverResponse:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            await asyncio.sleep(0.05)
            self.in_flight -= 1
            return DriverResponse(text="ANSWER: b", latency_seconds=0.05)

    driver = SlowDriver()
    _patch_driver(monkeypatch, driver)

    output = await run_evaluation(
        systems=["expert-service-gemini"],
        questions=_mc_questions(6),
        domain_id="d",
        concurrency=3,
    )

    assert driver.max_in_flight > 1
    assert driver.max_in_flight <= 3
    # Order is preserved regardless of completion order.
    ids = [r["question_id"] for r in output["systems"]["expert-service-gemini"]["results"]]
    assert ids == [f"Q{i}" for i in range(1, 7)]


@pytest.mark.asyncio
async def test_run_evaluation_processes_all_questions_despite_failures(monkeypatch):
    driver = FakeDriver(failures_before_success=1000)
    _patch_driver(monkeypatch, driver)

    output = await run_evaluation(
        systems=["expert-service-gemini"],
        questions=_mc_questions(3),
        domain_id="d",
        max_attempts=1,
        retry_delay=0,
        concurrency=2,
    )

    results = output["systems"]["expert-service-gemini"]["results"]
    assert len(results) == 3
    assert all(r["raw_response"].startswith("ERROR: ") for r in results)


@pytest.mark.asyncio
async def test_run_evaluation_respects_limit(monkeypatch):
    driver = FakeDriver()
    _patch_driver(monkeypatch, driver)

    output = await run_evaluation(
        systems=["expert-service-gemini"],
        questions=_mc_questions(4),
        domain_id="d",
        limit=2,
    )

    assert output["metadata"]["question_count"] == 2
    assert len(output["systems"]["expert-service-gemini"]["results"]) == 2


# --- Driver timeout configuration ---


def test_claude_driver_timeout_is_configurable():
    driver = ClaudeCodeDriver(cwd="/tmp", timeout=42.0)
    assert driver.timeout == 42.0
    assert ClaudeCodeDriver(cwd="/tmp").timeout == 300.0


def test_expert_service_driver_timeout_is_configurable():
    driver = ExpertServiceDriver("http://localhost:8000", "domain", "model", timeout=17.0)
    assert driver.timeout == 17.0
    assert ExpertServiceDriver("http://localhost:8000", "domain", "model").timeout == 300.0


def test_get_driver_passes_timeout_through():
    from eval.runner import get_driver

    driver = get_driver("expert-service-gemini", "d", "http://x", "~/tmp", timeout=99.0)
    assert isinstance(driver, ExpertServiceDriver)
    assert driver.timeout == 99.0

    driver = get_driver("claude-code", "d", "http://x", "~/tmp", timeout=99.0)
    assert isinstance(driver, ClaudeCodeDriver)
    assert driver.timeout == 99.0


def test_get_driver_defaults_to_300s():
    from eval.runner import get_driver

    assert get_driver("expert-service-claude", "d", "http://x", "~/tmp").timeout == 300.0
    assert get_driver("claude-code", "d", "http://x", "~/tmp").timeout == 300.0


# --- Consumer contract: report validation ---


def _valid_results() -> dict:
    result = QuestionResult(
        question_id="Q1",
        question_type="mc",
        raw_response="ANSWER: b",
        tool_calls=[],
        latency_seconds=1.0,
        mc_score=MCScore("Q1", "b", "b", True, "objective"),
    )
    return {
        "metadata": {
            "started_at": "2026-01-01T00:00:00+00:00",
            "question_count": 1,
            "systems": ["expert-service-gemini"],
        },
        "systems": {
            "expert-service-gemini": {
                "config": {"type": "expert-service-gemini", "model": "m"},
                "summary": {
                    "mc_correct": 1,
                    "mc_total": 1,
                    "mc_accuracy": 1.0,
                    "oe_avg_normalized": 0.0,
                    "oe_total": 0,
                    "avg_latency": 1.0,
                    "avg_tool_calls": 0.0,
                },
                "results": [_serialize_result(result)],
            }
        },
    }


def test_validate_results_accepts_valid_payload():
    assert validate_results(_valid_results()) is not None


def test_generate_report_rejects_missing_metadata():
    results = _valid_results()
    del results["metadata"]
    with pytest.raises(ValueError, match="metadata"):
        generate_report(results)


def test_validate_results_rejects_missing_system_keys():
    results = _valid_results()
    del results["systems"]["expert-service-gemini"]["summary"]
    with pytest.raises(ValueError, match="summary"):
        validate_results(results)


def test_validate_results_rejects_malformed_result_entry():
    results = _valid_results()
    results["systems"]["expert-service-gemini"]["results"][0] = {
        "question_id": "Q1",
        # missing question_type/raw_response/tool_calls/latency_seconds
    }
    with pytest.raises(ValueError, match="QuestionResult schema"):
        validate_results(results)


def test_validate_results_rejects_empty_systems():
    results = _valid_results()
    results["systems"] = {}
    with pytest.raises(ValueError, match="non-empty"):
        validate_results(results)


def test_generate_report_produces_markdown_from_valid_results():
    report = generate_report(_valid_results())
    assert "# Retrieval System Evaluation Report" in report
    assert "MC Accuracy" in report
