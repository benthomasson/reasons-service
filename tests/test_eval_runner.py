"""Tests for the evaluation runner summary serialization (issue #197)."""

import json

from eval.runner import QuestionResult, SystemResults
from eval.scoring import MCScore, OpenEndedScore


def _mc_result(qid: str, correct: bool) -> QuestionResult:
    return QuestionResult(
        question_id=qid,
        question_type="mc",
        raw_response="",
        tool_calls=[],
        latency_seconds=1.0,
        mc_score=MCScore(
            question_id=qid,
            expected="a",
            extracted="a" if correct else "b",
            correct=correct,
        ),
    )


def _oe_result(qid: str, total: int, total_max: int) -> QuestionResult:
    return QuestionResult(
        question_id=qid,
        question_type="open_ended",
        raw_response="",
        tool_calls=[],
        latency_seconds=1.0,
        oe_score=OpenEndedScore(
            question_id=qid,
            correctness=total,
            correctness_max=total_max,
            completeness=0,
            completeness_max=1,
            citation_quality=0,
        ),
    )


def test_summary_mc_accuracy_is_none_when_no_mc_questions():
    """mc_accuracy must be None (not 0.0) when there are no MC questions."""
    sr = SystemResults(system_name="test", config={})
    sr.results = [_oe_result("oe-1", 1, 2)]

    summary = sr.summary()
    assert summary["mc_total"] == 0
    assert summary["mc_accuracy"] is None
    assert sr.mc_accuracy() is None


def test_summary_mc_accuracy_none_with_no_results_at_all():
    sr = SystemResults(system_name="test", config={})

    summary = sr.summary()
    assert summary["mc_total"] == 0
    assert summary["mc_accuracy"] is None


def test_summary_mc_accuracy_zero_when_all_wrong():
    """A genuine 0% must still serialize as 0.0, distinguishable from None."""
    sr = SystemResults(system_name="test", config={})
    sr.results = [_mc_result("mc-1", False), _mc_result("mc-2", False)]

    summary = sr.summary()
    assert summary["mc_total"] == 2
    assert summary["mc_correct"] == 0
    assert summary["mc_accuracy"] == 0.0


def test_summary_mc_accuracy_correct_when_scored():
    sr = SystemResults(system_name="test", config={})
    sr.results = [
        _mc_result("mc-1", True),
        _mc_result("mc-2", False),
        _oe_result("oe-1", 1, 2),
    ]

    summary = sr.summary()
    assert summary["mc_total"] == 2
    assert summary["mc_correct"] == 1
    assert summary["mc_accuracy"] == 0.5


def test_summary_is_json_serializable_without_mc_questions():
    sr = SystemResults(system_name="test", config={})
    sr.results = [_oe_result("oe-1", 1, 2)]

    summary = sr.summary()
    dumped = json.loads(json.dumps(summary))
    assert dumped["mc_accuracy"] is None


def test_report_shows_na_for_empty_mc_set():
    """The markdown report must render N/A, not 0%, for an empty MC set."""
    from eval.report import generate_report

    results = {
        "metadata": {
            "started_at": "2026-12-20T00:00:00+00:00",
            "question_count": 1,
            "systems": ["test-system"],
        },
        "systems": {
            "test-system": {
                "config": {"type": "test-system"},
                "summary": {
                    "mc_correct": 0,
                    "mc_total": 0,
                    "mc_accuracy": None,
                    "oe_avg_normalized": 0.5,
                    "oe_total": 1,
                    "avg_latency": 1.0,
                    "avg_tool_calls": 0.0,
                },
                "results": [
                    {
                        "question_id": "oe-1",
                        "question_type": "open_ended",
                        "raw_response": "",
                        "tool_calls": [],
                        "latency_seconds": 1.0,
                    }
                ],
            }
        },
    }

    report = generate_report(results)
    assert "| MC Accuracy | N/A |" in report
    assert "(0%)" not in report
