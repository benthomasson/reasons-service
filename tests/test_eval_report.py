"""Tests for the markdown report generator (issue #137).

Failures must surface in the report instead of being silently absorbed.
"""

from eval.report import generate_report


def _results(results_by_system):
    systems = {}
    for name, results in results_by_system.items():
        systems[name] = {
            "config": {"type": name},
            "summary": {
                "mc_correct": 0,
                "mc_total": 0,
                "mc_unanswered": 0,
                "mc_failed": 0,
                "mc_accuracy": 0.0,
                "oe_avg_normalized": 0.0,
                "oe_total": 0,
                "errors": 0,
                "avg_latency": 0.0,
                "avg_tool_calls": 0.0,
            },
            "results": results,
        }
    return {
        "metadata": {
            "started_at": "2026-11-19T00:00:00+00:00",
            "question_count": 0,
            "systems": list(systems),
        },
        "systems": systems,
    }


def _mc(qid, expected, extracted, correct):
    return {
        "question_id": qid,
        "question_type": "mc",
        "raw_response": "ANSWER: b",
        "tool_calls": [],
        "latency_seconds": 1.0,
        "mc_score": {
            "question_id": qid,
            "expected": expected,
            "extracted": extracted,
            "correct": correct,
        },
    }


def _failed(qid, error, attempts=3):
    return {
        "question_id": qid,
        "question_type": "mc",
        "raw_response": "",
        "tool_calls": [],
        "latency_seconds": 0,
        "error": error,
        "attempts": attempts,
    }


def test_report_lists_transport_failures_in_errors_section():
    report = generate_report(
        _results(
            {
                "expert-service-gemini": [
                    _mc("Q1", "b", "b", True),
                    _failed("Q2", "TimeoutError: timed out"),
                ]
            }
        )
    )
    assert "## Errors" in report
    assert "**Q2** (expert-service-gemini): TimeoutError: timed out" in report
    assert "attempts=3" in report
    assert "| Failed Asks | 1 |" in report


def test_report_clean_run_has_no_error_entries():
    report = generate_report(
        _results({"expert-service-gemini": [_mc("Q1", "b", "b", True)]})
    )
    assert "No transport failures" in report
    assert "| Failed Asks | 0 |" in report


def test_report_distinguishes_unanswered_from_wrong_answer():
    report = generate_report(
        _results(
            {
                "expert-service-gemini": [
                    _mc("Q1", "b", "a", False),
                    _mc("Q2", "b", None, False),
                ]
            }
        )
    )
    assert "got=a" in report
    assert "got=(no answer extractable)" in report


def test_report_is_backward_compatible_with_old_result_files():
    """Result files written before this fix have no `errors` summary key."""
    results = _results(
        {
            "expert-service-gemini": [
                _mc("Q1", "b", "b", True),
                {
                    "question_id": "Q2",
                    "question_type": "mc",
                    "raw_response": "ERROR: connection reset",
                    "tool_calls": [],
                    "latency_seconds": 0,
                    "mc_score": {
                        "question_id": "Q2",
                        "expected": "b",
                        "extracted": "ERROR: connection reset"[:100],
                        "correct": False,
                    },
                },
            ]
        }
    )
    del results["systems"]["expert-service-gemini"]["summary"]["errors"]
    del results["systems"]["expert-service-gemini"]["summary"]["mc_unanswered"]
    del results["systems"]["expert-service-gemini"]["summary"]["mc_failed"]

    # Must not raise, and must not crash on a missing `error` key.
    report = generate_report(results)
    assert "# Retrieval System Evaluation Report" in report
