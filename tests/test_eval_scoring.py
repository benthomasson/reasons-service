"""Tests for MC answer extraction and scoring (issue #137).

A transport failure, a response with no extractable answer, and a genuinely
wrong answer must be three distinguishable outcomes.
"""

from eval.scoring import extract_answer, score_mc

QUESTION = {
    "id": "Q1",
    "text": "What is the underlying overlay network protocol used by automation mesh?",
    "choices": {
        "a": "WireGuard",
        "b": "Receptor",
        "c": "Flannel",
        "d": "Calico",
    },
    "correct": "b",
    "objective": "Understand the architecture of Ansible Automation Platform",
}


def test_extract_answer_from_answer_line():
    assert extract_answer("Some reasoning.\n\nANSWER: b") == "b"


def test_extract_answer_markdown_and_punctuation_variants():
    assert extract_answer("ANSWER: b)") == "b"
    assert extract_answer("ANSWER: **b**") == "b"
    assert extract_answer("ANSWER: B") == "b"
    assert extract_answer("ANSWER: a.") == "a"


def test_extract_answer_lone_letter_on_own_line():
    assert extract_answer("reasoning\n\nmore reasoning\n\nb") == "b"


def test_extract_answer_returns_none_when_nothing_extractable():
    """The fallback must not return truncated raw text (issue #137)."""
    response = (
        "I was unable to find documentation about this topic in the "
        "knowledge base, so I cannot give a definitive answer. Here is a "
        "long explanation that certainly contains no answer marker."
    )
    assert extract_answer(response) is None


def test_extract_answer_returns_none_for_non_letter_answer():
    """A verbose non-letter 'ANSWER:' is not a letter, so it is not an answer."""
    assert (
        extract_answer(
            "ANSWER: Unable to provide a definitive answer due to "
            "insufficient documentation."
        )
        is None
    )


def test_extract_answer_empty_response():
    assert extract_answer("") is None


def test_score_mc_correct():
    s = score_mc(QUESTION, "reasoning\n\nANSWER: b")
    assert s.correct is True
    assert s.extracted == "b"
    assert s.expected == "b"


def test_score_mc_wrong_answer():
    s = score_mc(QUESTION, "reasoning\n\nANSWER: a")
    assert s.correct is False
    assert s.extracted == "a"
    assert s.expected == "b"


def test_score_mc_unextractable_response_is_incorrect_without_claiming_an_answer():
    """No answer extracted != a wrong letter: extracted is None, not raw text."""
    response = (
        "I could not find anything about this in the knowledge base, so I "
        "have no answer to offer here at all."
    )
    s = score_mc(QUESTION, response)
    assert s.correct is False
    assert s.extracted is None
    assert s.expected == "b"


def test_score_mc_unextractable_differs_from_wrong_answer():
    """The two failure shapes must not serialize identically."""
    wrong = score_mc(QUESTION, "ANSWER: a")
    unanswered = score_mc(QUESTION, "I have no answer.")

    assert wrong.extracted == "a"
    assert unanswered.extracted is None
    assert wrong != unanswered
