"""Tests for eval judge calibration: multi-judge averaging, few-shot prompt, corpus-aware citations."""

import asyncio
import json
from unittest.mock import patch

import pytest

from eval.scoring import (
    DEFAULT_JUDGE_MODELS,
    JUDGE_PROMPT,
    average_judge_scores,
    build_judge_prompt,
    judge_open_ended,
    parse_judge_output,
    verify_citations,
)

QUESTION = {
    "id": "OE2",
    "text": "What is the platform gateway in AAP 2.6 and what problem does it solve?",
    "rubric": {
        "correctness": "Platform gateway provides a unified web interface and single entry point for all AAP components (controller, hub, EDA). Introduced in 2.5.",
        "completeness": "Should mention: unified UI, single authentication entry point, replaces separate component logins",
        "key_facts": [
            "Platform gateway provides a unified web interface for all AAP components",
            "Single sign-on entry point replacing separate logins for controller, hub, EDA",
            "Introduced in AAP 2.5",
            "Handles authentication and routing to component services",
        ],
        "max_score": 10,
    },
}


def _judge_output(c, e, a, max_score=10):
    return (
        f"CORRECTNESS: {c}/{max_score} — correct because\n"
        f"COMPLETENESS: {e}/{max_score} — complete because\n"
        f"CITATION_QUALITY: {a}/3 — citation because\n"
    )


class TestParseJudgeOutput:
    def test_parses_all_dimensions(self):
        c, e, a, just = parse_judge_output(_judge_output(10, 8, 3))
        assert (c, e, a) == (10, 8, 3)
        assert just["correctness"] == "correct because"

    def test_clamps_scores_above_max(self):
        c, e, a, _ = parse_judge_output(_judge_output(15, 12, 5))
        assert (c, e, a) == (10, 10, 3)

    def test_missing_dimension_scores_zero(self):
        c, e, a, _ = parse_judge_output("no scores here")
        assert (c, e, a) == (0, 0, 0)

    def test_respects_non_default_max_score(self):
        c, e, a, _ = parse_judge_output(_judge_output(5, 4, 2, max_score=5), max_score=5)
        assert (c, e, a) == (5, 4, 2)


class TestAverageJudgeScores:
    def test_averages_across_judges(self):
        scores = [
            {"correctness": 10, "completeness": 8, "citation_quality": 3},
            {"correctness": 6, "completeness": 4, "citation_quality": 1},
        ]
        assert average_judge_scores(scores) == (8, 6, 2)

    def test_single_judge_passthrough(self):
        scores = [{"correctness": 9, "completeness": 7, "citation_quality": 2}]
        assert average_judge_scores(scores) == (9, 7, 2)

    def test_clamps_average_to_max(self):
        scores = [
            {"correctness": 10, "completeness": 10, "citation_quality": 3},
            {"correctness": 10, "completeness": 10, "citation_quality": 3},
        ]
        assert average_judge_scores(scores) == (10, 10, 3)

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            average_judge_scores([])


class TestBuildJudgePrompt:
    def test_prompt_contains_calibration_anchors(self):
        prompt = build_judge_prompt(QUESTION, "some answer")
        assert "CALIBRATION ANCHORS" in prompt
        assert "COMPLETENESS (fraction of the rubric's key facts covered)" in prompt

    def test_prompt_contains_fewshot_examples_for_10_point_scale(self):
        prompt = build_judge_prompt(QUESTION, "some answer")
        assert "CALIBRATION EXAMPLE 1 — STRONG ANSWER" in prompt
        assert "CALIBRATION EXAMPLE 2 — WEAK ANSWER" in prompt
        assert "CORRECTNESS: 10/10" in prompt
        assert "CORRECTNESS: 4/10" in prompt

    def test_prompt_omits_fewshot_examples_for_other_scales(self):
        q = {**QUESTION, "rubric": {**QUESTION["rubric"], "max_score": 5}}
        prompt = build_judge_prompt(q, "some answer", max_score=5)
        assert "CALIBRATION EXAMPLE" not in prompt
        assert "5 = every stated fact" in prompt

    def test_prompt_contains_question_rubric_and_response(self):
        prompt = build_judge_prompt(QUESTION, "the system response text")
        assert QUESTION["text"] in prompt
        assert "Single sign-on entry point" in prompt
        assert "the system response text" in prompt

    def test_prompt_includes_source_corpus_when_provided(self):
        corpus = ["entry 2b90e1f4c7aa: platform gateway unified access"]
        prompt = build_judge_prompt(QUESTION, "answer", source_corpus=corpus)
        assert "SOURCE CORPUS INDEX" in prompt
        assert "entry 2b90e1f4c7aa" in prompt
        assert "must score 0" in prompt

    def test_prompt_omits_corpus_section_when_not_provided(self):
        prompt = build_judge_prompt(QUESTION, "answer")
        assert "SOURCE CORPUS INDEX" not in prompt

    def test_prompt_is_stable_across_calls(self):
        """Same inputs must produce the same prompt, so scores stay comparable."""
        a = build_judge_prompt(QUESTION, "answer")
        b = build_judge_prompt(QUESTION, "answer")
        assert a == b

    def test_judge_prompt_template_formats_with_calibration(self):
        formatted = JUDGE_PROMPT.format(
            calibration="ANCHORS",
            question="q",
            correctness="c",
            completeness="c",
            key_facts="[]",
            max_score=10,
            response="r",
        )
        assert "ANCHORS" in formatted
        assert "comparable across runs" in formatted


class TestVerifyCitations:
    def test_finds_fabricated_citation(self):
        corpus = ["entry abc123: gateway facts"]
        bad = verify_citations("Gateway facts [entry: fake999]", corpus)
        assert bad == ["fake999"]

    def test_valid_citation_not_flagged(self):
        corpus = ["entry abc123: gateway facts"]
        bad = verify_citations("Gateway facts [entry: abc123]", corpus)
        assert bad == []

    def test_handles_belief_and_source_tags(self):
        corpus = ["belief: gw-belief-1", "source: install-guide"]
        bad = verify_citations(
            "[belief: gw-belief-1] and [source: install-guide] and [entry: nope]",
            corpus,
        )
        assert bad == ["nope"]

    def test_no_tags_no_findings(self):
        assert verify_citations("no citations at all", ["corpus"]) == []


class TestJudgeOpenEnded:
    def _fake_subprocess(self, outputs):
        """Return a patcher for create_subprocess_exec yielding canned judge output."""
        calls = []

        class FakeProc:
            def __init__(self, out):
                self._out = out

            async def communicate(self):
                return self._out.encode(), b""

        async def fake_exec(*args, **kwargs):
            model = args[args.index("--model") + 1]
            prompt = args[-1]
            calls.append({"model": model, "prompt": prompt})
            return FakeProc(outputs[model])

        patcher = patch("eval.scoring.asyncio.create_subprocess_exec", side_effect=fake_exec)
        return patcher, calls

    def test_averages_scores_across_default_judges(self):
        outputs = {
            "sonnet": _judge_output(10, 8, 3),
            "opus": _judge_output(6, 4, 1),
        }
        patcher, calls = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(judge_open_ended(QUESTION, "the answer"))

        assert score.question_id == "OE2"
        assert (score.correctness, score.completeness, score.citation_quality) == (8, 6, 2)
        assert score.total == 16
        assert score.total_max == 23
        assert set(score.judge_scores) == set(DEFAULT_JUDGE_MODELS)
        assert score.judge_scores["sonnet"]["correctness"] == 10
        assert score.judge_scores["opus"]["correctness"] == 6

        # Every judge model got the same calibrated prompt
        assert len(calls) == 2
        assert calls[0]["prompt"] == calls[1]["prompt"]
        assert calls[0]["model"] == "sonnet"
        assert calls[1]["model"] == "opus"
        assert "CALIBRATION ANCHORS" in calls[0]["prompt"]

    def test_single_judge_failure_does_not_zero_the_score(self):
        """One failing judge must not silently zero out dimensions (old behavior)."""

        class FakeProc:
            def __init__(self, out=None, raise_on_communicate=False):
                self._out = out
                self._raise = raise_on_communicate

            async def communicate(self):
                if self._raise:
                    raise TimeoutError()
                return (self._out or "").encode(), b""

        async def fake_exec(*args, **kwargs):
            model = args[args.index("--model") + 1]
            if model == "opus":
                return FakeProc(raise_on_communicate=True)
            return FakeProc(_judge_output(9, 7, 2))

        with patch("eval.scoring.asyncio.create_subprocess_exec", side_effect=fake_exec):
            score = asyncio.run(judge_open_ended(QUESTION, "the answer"))

        assert (score.correctness, score.completeness, score.citation_quality) == (9, 7, 2)
        assert list(score.judge_scores) == ["sonnet"]

    def test_raises_when_all_judges_fail(self):
        async def fake_exec(*args, **kwargs):
            raise OSError("claude binary not found")

        with (
            patch("eval.scoring.asyncio.create_subprocess_exec", side_effect=fake_exec),
            pytest.raises(RuntimeError, match="all judges failed"),
        ):
            asyncio.run(judge_open_ended(QUESTION, "the answer"))

    def test_explicit_single_judge_list(self):
        outputs = {"sonnet": _judge_output(5, 5, 1)}
        patcher, calls = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(
                judge_open_ended(QUESTION, "the answer", judge_models=["sonnet"])
            )
        assert (score.correctness, score.completeness, score.citation_quality) == (5, 5, 1)
        assert len(calls) == 1

    def test_source_corpus_passed_to_judges_and_fabricated_citations_capped(self):
        outputs = {
            "sonnet": _judge_output(10, 10, 3),
            "opus": _judge_output(10, 10, 3),
        }
        corpus = ["entry real123: platform gateway"]
        patcher, calls = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(
                judge_open_ended(
                    QUESTION,
                    "Answer citing [entry: fake999] for everything",
                    source_corpus=corpus,
                )
            )
        # Judges were given the corpus to verify citations against
        assert "SOURCE CORPUS INDEX" in calls[0]["prompt"]
        assert "entry real123" in calls[0]["prompt"]
        # The only citation is fabricated, so citation quality is capped to 0
        assert score.citation_quality == 0
        assert score.correctness == 10

    def test_mixed_citations_cap_to_partial_credit(self):
        outputs = {
            "sonnet": _judge_output(10, 10, 3),
            "opus": _judge_output(10, 10, 3),
        }
        corpus = ["entry real123: platform gateway"]
        patcher, _ = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(
                judge_open_ended(
                    QUESTION,
                    "Answer citing [entry: real123] and [entry: fake999]",
                    source_corpus=corpus,
                )
            )
        assert 0 < score.citation_quality <= 1

    def test_valid_citations_not_capped(self):
        outputs = {
            "sonnet": _judge_output(10, 10, 3),
            "opus": _judge_output(10, 10, 3),
        }
        corpus = ["entry real123: platform gateway", "belief: gw-belief-1"]
        patcher, _ = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(
                judge_open_ended(
                    QUESTION,
                    "Answer citing [entry: real123] and [belief: gw-belief-1]",
                    source_corpus=corpus,
                )
            )
        assert score.citation_quality == 3

    def test_justifications_are_attributed_per_judge(self):
        outputs = {
            "sonnet": _judge_output(10, 8, 3),
            "opus": _judge_output(8, 6, 2),
        }
        patcher, _ = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(judge_open_ended(QUESTION, "the answer"))
        assert score.justifications["correctness"].startswith("[sonnet]")
        assert "correct because" in score.justifications["correctness"]

    def test_scores_serialize_to_json(self):
        outputs = {
            "sonnet": _judge_output(10, 8, 3),
            "opus": _judge_output(8, 6, 2),
        }
        patcher, _ = self._fake_subprocess(outputs)
        with patcher:
            score = asyncio.run(judge_open_ended(QUESTION, "the answer"))
        from dataclasses import asdict

        payload = json.dumps(asdict(score))
        assert "judge_scores" in payload
