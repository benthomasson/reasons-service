"""Scoring: MC exact-match and LLM-as-judge for open-ended."""

import asyncio
import json
import os
import re
from dataclasses import dataclass


def extract_answer(response: str) -> str:
    """Extract the answer letter from LLM response.

    Ported from expert-agent-builder/expert_build/exam.py.
    """
    # Look for ANSWER: line
    match = re.search(r"ANSWER:\s*(.+)", response, re.IGNORECASE)
    if match:
        ans = match.group(1).strip()
        # Extract letter from formats like "b)", "b.", "b:", "b ", "b**", "**b**"
        letter_match = re.match(r"\*{0,2}([a-d])\*{0,2}[.):\s*]", ans, re.IGNORECASE)
        if letter_match:
            return letter_match.group(1).lower()
        # Plain letter possibly with trailing markdown
        clean = re.sub(r"[*_`]", "", ans).strip()
        if len(clean) == 1 and clean.lower() in "abcd":
            return clean.lower()
        return ans

    # Fallback: look for a single letter on its own line
    lines = response.strip().split("\n")
    for line in reversed(lines):
        line = re.sub(r"[*_`]", "", line).strip()
        if re.match(r"^[a-d]$", line, re.IGNORECASE):
            return line.lower()

    return response.strip()[:100]


@dataclass
class MCScore:
    question_id: str
    expected: str
    extracted: str
    correct: bool
    objective: str | None = None


def score_mc(question: dict, response: str) -> MCScore:
    """Score a multiple-choice question."""
    extracted = extract_answer(response)
    expected = question["correct"].strip().lower()
    return MCScore(
        question_id=question["id"],
        expected=expected,
        extracted=extracted,
        correct=extracted == expected,
        objective=question.get("objective"),
    )


@dataclass
class OpenEndedScore:
    question_id: str
    correctness: int
    correctness_max: int
    completeness: int
    completeness_max: int
    citation_quality: int
    citation_max: int = 3
    justifications: dict | None = None
    judge_scores: dict | None = None

    @property
    def total(self) -> int:
        return self.correctness + self.completeness + self.citation_quality

    @property
    def total_max(self) -> int:
        return self.correctness_max + self.completeness_max + self.citation_max


#: Judge models used to score each open-ended response. Multiple models reduce
#: the single-judge failure mode: scores are averaged, so one miscalibrated or
#: failing judge cannot by itself determine the result.
DEFAULT_JUDGE_MODELS = ["sonnet", "opus"]

#: Score-band anchors used to calibrate the judge. Written against a 10-point
#: scale (the rubric max_score used by eval/open_ended.json).
SCORE_ANCHORS = """CALIBRATION ANCHORS — apply these bands consistently on every evaluation:
- CORRECTNESS:
  {max_score} = every stated fact is accurate and rubric-consistent; no hallucinations.
  {high} = accurate overall; at most one minor imprecision that does not mislead.
  {mid} = mostly accurate but contains a clear factual error or an unsupported claim.
  {low} = several factual errors, or a hallucination that materially misleads.
  0 = predominantly wrong or fabricated.
- COMPLETENESS (fraction of the rubric's key facts covered):
  {max_score} = covers essentially all key facts with correct depth.
  {high} = covers most key facts; misses one or two secondary ones.
  {mid} = covers about half of the key facts.
  {low} = covers few key facts; the answer is largely incomplete.
  0 = none of the key facts.
- CITATION_QUALITY:
  3 = cites specific, verifiable references (entry IDs, belief IDs, document sections) that support the claims.
  2 = cites references, but some are vague or only partially support the claims.
  1 = only generic references (e.g. "the documentation") with no specific locator.
  0 = no references at all, or references that do not match the claims made.
"""

#: A worked strong example (scored against the 10-point scale).
FEWSHOT_STRONG = """CALIBRATION EXAMPLE 1 — STRONG ANSWER
QUESTION: {question}
Key facts: {key_facts}
SYSTEM RESPONSE:
{response}
Expected scores (do not re-litigate; use as an anchor):
CORRECTNESS: 10/10 — All stated facts are accurate and consistent with the rubric.
COMPLETENESS: 9/10 — Covers all key facts; misses the ansible-builder detail.
CITATION_QUALITY: 3/3 — Cites specific entry and belief IDs that exist and support the claims.
"""

#: A worked weak example (scored against the 10-point scale).
FEWSHOT_WEAK = """CALIBRATION EXAMPLE 2 — WEAK ANSWER
QUESTION: {question}
Key facts: {key_facts}
SYSTEM RESPONSE:
{response}
Expected scores (do not re-litigate; use as an anchor):
CORRECTNESS: 4/10 — Repeats one accurate fact but asserts a wrong component and invents a feature.
COMPLETENESS: 2/10 — Mentions only one of the key facts.
CITATION_QUALITY: 1/3 — References "the docs" generically with no specific locator.
"""

#: Ground-truth inputs backing the few-shot examples above. Both are written
#: against a rubric max_score of 10, so they are only injected when the rubric
#: uses that scale; otherwise only the score-band anchors calibrate the judge.
FEWSHOT_EXAMPLES = [
    {
        "question": (
            "What is the platform gateway in AAP 2.6 and what problem does it solve?"
        ),
        "key_facts": [
            "Platform gateway provides a unified web interface for all AAP components",
            "Single sign-on entry point replacing separate logins for controller, hub, EDA",
            "Introduced in AAP 2.5",
            "Handles authentication and routing to component services",
        ],
        "response": (
            "The platform gateway (introduced in AAP 2.5) is the single entry point "
            "for all AAP components. It provides a unified web interface and single "
            "sign-on, replacing the separate logins previously needed for automation "
            "controller, private automation hub, and EDA controller. It handles "
            "authentication and routes requests to the component services "
            "(entry: 2b90e1f4c7aa; belief: platform-gateway-unifies-component-access)."
        ),
    },
    {
        "question": (
            "What is the platform gateway in AAP 2.6 and what problem does it solve?"
        ),
        "key_facts": [
            "Platform gateway provides a unified web interface for all AAP components",
            "Single sign-on entry point replacing separate logins for controller, hub, EDA",
            "Introduced in AAP 2.5",
            "Handles authentication and routing to component services",
        ],
        "response": (
            "The platform gateway is a monitoring dashboard that ships with AAP. "
            "It runs playbooks on a schedule and includes a built-in backup engine. "
            "It was introduced in AAP 2.5. See the docs for details."
        ),
    },
]

CORPUS_SECTION = """SOURCE CORPUS INDEX — entries, beliefs, and sources that may be cited:
{source_corpus}

When scoring CITATION_QUALITY, verify cited references against this index. A
reference that does not appear in the index (a fabricated or unverifiable
citation) must score 0, not the same as a valid one.
"""

JUDGE_PROMPT = """You are a calibrated evaluator scoring an AI system's answer to a domain question about Ansible Automation Platform 2.6.

Score bands are defined by the calibration anchors and the worked examples below. Apply them exactly and consistently: identical quality must receive identical scores regardless of run order, so that scores remain comparable across runs.

{calibration}

QUESTION: {question}

RUBRIC:
- Correctness criteria: {correctness}
- Completeness criteria: {completeness}
- Key facts that should be mentioned: {key_facts}
- Maximum score: {max_score}

SYSTEM RESPONSE:
{response}

Score this response on three dimensions. For each, provide a score and one-sentence justification.

1. CORRECTNESS (0-{max_score}): Are the stated facts accurate? Any hallucinations?
2. COMPLETENESS (0-{max_score}): Does it cover the key facts listed in the rubric?
3. CITATION_QUALITY (0-3): Does it reference specific entries, beliefs, source documents, or documentation sections — and do those references check out?

Format your response EXACTLY as:
CORRECTNESS: <score>/{max_score} — <justification>
COMPLETENESS: <score>/{max_score} — <justification>
CITATION_QUALITY: <score>/3 — <justification>"""


def build_judge_prompt(
    question: dict,
    response: str,
    max_score: int = 10,
    source_corpus: list[str] | None = None,
) -> str:
    """Build the judge prompt with calibration anchors and few-shot examples."""
    rubric = question["rubric"]

    calibration_parts = [
        SCORE_ANCHORS.format(
            max_score=max_score,
            high=round(max_score * 0.9),
            mid=round(max_score * 0.5),
            low=round(max_score * 0.2),
        )
    ]
    # The worked examples are scored on the 10-point scale; only inject them
    # when the rubric uses the same scale so they remain valid anchors.
    if max_score == 10:
        strong = FEWSHOT_EXAMPLES[0]
        weak = FEWSHOT_EXAMPLES[1]
        calibration_parts.append(
            FEWSHOT_STRONG.format(
                question=strong["question"],
                key_facts=json.dumps(strong["key_facts"]),
                response=strong["response"],
            )
        )
        calibration_parts.append(
            FEWSHOT_WEAK.format(
                question=weak["question"],
                key_facts=json.dumps(weak["key_facts"]),
                response=weak["response"],
            )
        )
    calibration = "\n".join(calibration_parts)

    if source_corpus:
        calibration += "\n" + CORPUS_SECTION.format(
            source_corpus="\n".join(f"- {s}" for s in source_corpus)
        )

    return JUDGE_PROMPT.format(
        calibration=calibration,
        question=question["text"],
        correctness=rubric.get("correctness", ""),
        completeness=rubric.get("completeness", ""),
        key_facts=json.dumps(rubric.get("key_facts", [])),
        max_score=max_score,
        response=response,
    )


def parse_judge_output(judge_text: str, max_score: int = 10) -> tuple[int, int, int, dict]:
    """Parse the judge's formatted output into (correctness, completeness, citation, justifications)."""
    justifications = {}

    def parse_dim(name: str, max_val: int) -> int:
        m = re.search(rf"{name}:\s*(\d+)/{max_val}", judge_text, re.IGNORECASE)
        if m:
            # Capture justification
            full = re.search(rf"{name}:\s*\d+/{max_val}\s*[—-]\s*(.+)", judge_text, re.IGNORECASE)
            if full:
                justifications[name.lower()] = full.group(1).strip()
            return min(int(m.group(1)), max_val)
        return 0

    correctness = parse_dim("CORRECTNESS", max_score)
    completeness = parse_dim("COMPLETENESS", max_score)
    citation = parse_dim("CITATION_QUALITY", 3)

    return correctness, completeness, citation, justifications


def average_judge_scores(judge_scores: list[dict], max_score: int = 10) -> tuple[int, int, int]:
    """Average dimension scores across multiple judges.

    judge_scores is a list of {"correctness", "completeness", "citation_quality"}
    dicts, one per judge. Raises ValueError when the list is empty.
    """
    if not judge_scores:
        raise ValueError("no judge scores to average")

    def avg(dim: str, max_val: int) -> int:
        return min(round(sum(j[dim] for j in judge_scores) / len(judge_scores)), max_val)

    return (
        avg("correctness", max_score),
        avg("completeness", max_score),
        avg("citation_quality", 3),
    )


CITATION_TAG_RE = re.compile(
    r"\[(?:entry|belief|source|document|doc)\s*[:#]?\s*([^\]]+)\]", re.IGNORECASE
)


def verify_citations(response: str, source_corpus: list[str]) -> list[str]:
    """Return citation tags from the response that are not found in the corpus."""
    corpus_blob = "\n".join(source_corpus)
    unverifiable = []
    for m in CITATION_TAG_RE.finditer(response):
        tag = m.group(1).strip()
        if tag and tag.lower() not in corpus_blob.lower():
            unverifiable.append(tag)
    return unverifiable


async def _run_judge(prompt: str, judge_model: str) -> str:
    """Run one judge model via `claude -p` and return its raw output."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", "--model", judge_model, prompt,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
    return stdout.decode()


async def judge_open_ended(
    question: dict,
    response: str,
    judge_models: list[str] | None = None,
    source_corpus: list[str] | None = None,
) -> OpenEndedScore:
    """Score an open-ended answer with multiple LLM judges and average their scores.

    judge_models defaults to DEFAULT_JUDGE_MODELS. Passing a single-element
    list keeps the historical single-judge behavior. source_corpus, when
    provided, is given to the judges so citation quality can be verified
    against the actual knowledge base.
    """
    if judge_models is None:
        judge_models = DEFAULT_JUDGE_MODELS

    rubric = question["rubric"]
    max_score = rubric.get("max_score", 10)

    prompt = build_judge_prompt(question, response, max_score=max_score, source_corpus=source_corpus)

    # Run every judge; a single judge failing must not zero out the score.
    errors = []
    per_judge = {}
    justifications = {}
    for judge_model in judge_models:
        try:
            judge_text = await _run_judge(prompt, judge_model)
        except Exception as e:  # noqa: BLE001 — one judge failure must not sink the run
            errors.append(f"{judge_model}: {e}")
            continue
        correctness, completeness, citation, just = parse_judge_output(judge_text, max_score)
        per_judge[judge_model] = {
            "correctness": correctness,
            "completeness": completeness,
            "citation_quality": citation,
        }
        justifications[judge_model] = just

    if not per_judge:
        raise RuntimeError(f"all judges failed: {'; '.join(errors) or 'no judges configured'}")

    correctness, completeness, citation = average_judge_scores(
        list(per_judge.values()), max_score
    )

    # Merge justifications across judges, keeping the first justification seen
    # per dimension and prefixing it with the judge that produced it.
    merged = {}
    for judge_model, just in justifications.items():
        for dim, text in just.items():
            merged.setdefault(dim, f"[{judge_model}] {text}")

    # Deterministic citation verification: when a corpus is provided, a
    # fabricated citation must not score like a valid one even if a judge
    # model ignores the prompt instruction to check the index.
    if source_corpus:
        tags = [t.strip() for t in CITATION_TAG_RE.findall(response)]
        unverifiable = verify_citations(response, source_corpus)
        if tags and len(unverifiable) == len(tags):
            citation = 0
        elif unverifiable:
            citation = min(citation, 1)

    return OpenEndedScore(
        question_id=question["id"],
        correctness=correctness,
        correctness_max=max_score,
        completeness=completeness,
        completeness_max=max_score,
        citation_quality=citation,
        justifications=merged,
        judge_scores=per_judge,
    )
