"""Evaluation runner — orchestrates questions across systems."""

import asyncio
import json
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from eval.scoring import MCScore, OpenEndedScore, judge_open_ended, score_mc
from eval.systems import ClaudeCodeDriver, ExpertServiceDriver

# Bounded concurrency for questions within a system, driver retries per question,
# and the backoff base (seconds) between retries.
DEFAULT_CONCURRENCY = 4
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0


class QuestionValidationError(ValueError):
    """Raised when a question does not satisfy the eval input schema."""


def _require(question: dict, key: str, source: str) -> object:
    """Return question[key] or raise a QuestionValidationError."""
    try:
        return question[key]
    except (KeyError, TypeError):
        raise QuestionValidationError(
            f"{source}: missing required field '{key}' in {question!r}"
        ) from None


def validate_question(question: dict, source: str = "questions") -> dict:
    """Validate a question against the eval input schema.

    Multiple-choice questions require a non-empty 'id', 'text', a non-empty
    'choices' mapping, and a 'correct' answer present among those choices.
    Open-ended questions require a non-empty 'id', 'text', and a 'rubric' dict
    with numeric 'correctness' and 'completeness' criteria.
    """
    if not isinstance(question, dict):
        raise QuestionValidationError(f"{source}: question is not an object: {question!r}")

    qid = _require(question, "id", source)
    if not isinstance(qid, str) or not qid.strip():
        raise QuestionValidationError(f"{source}: 'id' must be a non-empty string: {qid!r}")

    text = _require(question, "text", source)
    if not isinstance(text, str) or not text.strip():
        raise QuestionValidationError(
            f"{source}: question {qid!r} 'text' must be a non-empty string: {text!r}"
        )

    q_type = question.get("type", "mc")
    if q_type == "mc":
        choices = _require(question, "choices", source)
        if not isinstance(choices, dict) or not choices:
            raise QuestionValidationError(
                f"{source}: question {qid!r} 'choices' must be a non-empty object"
            )
        for letter, choice_text in choices.items():
            if not isinstance(choice_text, str) or not choice_text.strip():
                raise QuestionValidationError(
                    f"{source}: question {qid!r} choice {letter!r} must be a non-empty string"
                )
        correct = _require(question, "correct", source)
        if not isinstance(correct, str) or not correct.strip():
            raise QuestionValidationError(
                f"{source}: question {qid!r} 'correct' must be a non-empty string: {correct!r}"
            )
        if correct.strip() not in choices:
            raise QuestionValidationError(
                f"{source}: question {qid!r} 'correct' {correct.strip()!r} "
                f"must be one of {sorted(choices)}"
            )
    elif q_type == "open_ended":
        rubric = _require(question, "rubric", source)
        if not isinstance(rubric, dict):
            raise QuestionValidationError(
                f"{source}: question {qid!r} 'rubric' must be an object: {rubric!r}"
            )
        for key in ("correctness", "completeness"):
            criterion = _require(rubric, key, source)
            if not isinstance(criterion, str) or not criterion.strip():
                raise QuestionValidationError(
                    f"{source}: question {qid!r} rubric.{key} must be a non-empty string"
                )
        max_score = rubric.get("max_score", 10)
        if not isinstance(max_score, (int, float)) or isinstance(max_score, bool) or max_score <= 0:
            raise QuestionValidationError(
                f"{source}: question {qid!r} rubric.max_score must be a positive number"
            )
    else:
        raise QuestionValidationError(f"{source}: question {qid!r} has unknown type {q_type!r}")

    return question


@dataclass
class QuestionResult:
    question_id: str
    question_type: str
    raw_response: str
    tool_calls: list[dict]
    latency_seconds: float
    mc_score: MCScore | None = None
    oe_score: OpenEndedScore | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    attempts: int = 1


@dataclass
class SystemResults:
    system_name: str
    config: dict
    results: list[QuestionResult] = field(default_factory=list)

    @property
    def mc_results(self) -> list[QuestionResult]:
        return [r for r in self.results if r.question_type == "mc"]

    @property
    def oe_results(self) -> list[QuestionResult]:
        return [r for r in self.results if r.question_type == "open_ended"]

    def mc_accuracy(self) -> float:
        mc = self.mc_results
        if not mc:
            return 0.0
        return sum(1 for r in mc if r.mc_score and r.mc_score.correct) / len(mc)

    def summary(self) -> dict:
        mc = self.mc_results
        oe = self.oe_results
        mc_correct = sum(1 for r in mc if r.mc_score and r.mc_score.correct)

        oe_scores = [r.oe_score for r in oe if r.oe_score]
        oe_avg = (
            sum(s.total / s.total_max for s in oe_scores) / len(oe_scores)
            if oe_scores
            else 0.0
        )

        all_results = self.results
        return {
            "mc_correct": mc_correct,
            "mc_total": len(mc),
            "mc_accuracy": round(self.mc_accuracy(), 4),
            "oe_avg_normalized": round(oe_avg, 4),
            "oe_total": len(oe),
            "avg_latency": round(
                sum(r.latency_seconds for r in all_results) / len(all_results), 2
            )
            if all_results
            else 0,
            "avg_tool_calls": round(
                sum(len(r.tool_calls) for r in all_results) / len(all_results), 2
            )
            if all_results
            else 0,
        }


def load_questions(mc_path: Path | None, oe_path: Path | None) -> list[dict]:
    """Load questions from JSON files, validating each against the input schema."""
    questions = []
    for path, q_type in ((mc_path, "mc"), (oe_path, "open_ended")):
        if not path or not path.exists():
            continue
        data = json.loads(path.read_text())
        entries = data["questions"]
        if not isinstance(entries, list):
            raise QuestionValidationError(
                f"{path}: 'questions' must be a list, got {type(entries).__name__}"
            )
        for i, q in enumerate(entries, 1):
            if not isinstance(q, dict):
                raise QuestionValidationError(f"{path}: question #{i} is not an object: {q!r}")
            q["type"] = q_type
            validate_question(q, source=f"{path}#{i}")
            questions.append(q)
    return questions


def format_mc_question(q: dict) -> str:
    """Format an MC question with choices."""
    lines = [q["text"]]
    if q.get("choices"):
        for letter, text in sorted(q["choices"].items()):
            lines.append(f"  {letter}) {text}")
    return "\n".join(lines)


def get_driver(
    system_name: str,
    domain_id: str,
    base_url: str,
    aap_dir: str,
    timeout_seconds: float | None = None,
):
    """Create a driver for the given system name."""
    if system_name == "claude-code":
        return ClaudeCodeDriver(cwd=aap_dir, timeout_seconds=timeout_seconds)
    elif system_name == "expert-service-gemini":
        return ExpertServiceDriver(base_url, domain_id, "gemini-2.5-pro", timeout_seconds)
    elif system_name == "expert-service-claude":
        return ExpertServiceDriver(
            base_url, domain_id, "claude-sonnet-4-5@20250929", timeout_seconds
        )
    else:
        raise ValueError(f"Unknown system: {system_name}")


async def ask_with_retry(driver, question: str, max_attempts: int, backoff_seconds: float):
    """Call driver.ask() up to max_attempts times, backing off between failures."""
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = await driver.ask(question)
            response.attempts = attempt
            return response
        except Exception as e:  # noqa: BLE001 — retry any driver failure
            last_error = e
            if attempt < max_attempts:
                await asyncio.sleep(backoff_seconds * attempt)
    raise last_error


async def run_evaluation(
    systems: list[str],
    questions: list[dict],
    domain_id: str,
    base_url: str = "http://localhost:8000",
    aap_dir: str = "~/git/aap-expert",
    limit: int | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
    timeout_seconds: float | None = None,
) -> dict:
    """Run all questions through all systems and score results."""
    if limit:
        questions = questions[:limit]

    started = datetime.now(timezone.utc).isoformat()
    all_system_results = {}

    for system_name in systems:
        driver = get_driver(system_name, domain_id, base_url, aap_dir, timeout_seconds)
        config = {"type": system_name}
        if isinstance(driver, ClaudeCodeDriver):
            config["cwd"] = driver.cwd
        else:
            config["model"] = driver.model

        sr = SystemResults(system_name=system_name, config=config)
        total = len(questions)

        print(f"\n{'='*60}", file=sys.stderr)
        print(
            f"System: {system_name} ({total} questions, "
            f"concurrency={concurrency}, max_attempts={max_attempts})",
            file=sys.stderr,
        )
        print(f"{'='*60}", file=sys.stderr)

        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def run_one(q: dict) -> QuestionResult:
            q_type = q["type"]
            q_text = format_mc_question(q) if q_type == "mc" else q["text"]
            try:
                async with semaphore:
                    response = await ask_with_retry(
                        driver, q_text, max_attempts, retry_backoff_seconds
                    )

                # Score
                mc_score = None
                oe_score = None

                if q_type == "mc":
                    mc_score = score_mc(q, response.text)
                    status = (
                        "CORRECT" if mc_score.correct
                        else f"WRONG (got={mc_score.extracted}, expected={mc_score.expected})"
                    )
                else:
                    try:
                        oe_score = await judge_open_ended(q, response.text)
                        status = f"score={oe_score.total}/{oe_score.total_max}"
                    except Exception as e:
                        status = f"JUDGE ERROR — {e}"

                cost_str = f", ${response.cost_usd:.4f}" if response.cost_usd else ""
                print(
                    f"  {q['id']}: {status} ({response.latency_seconds:.1f}s, "
                    f"{len(response.tool_calls)} tools{cost_str}, "
                    f"{response.attempts} attempt(s))",
                    file=sys.stderr,
                )

                return QuestionResult(
                    question_id=q["id"],
                    question_type=q_type,
                    raw_response=response.text,
                    tool_calls=response.tool_calls,
                    latency_seconds=response.latency_seconds,
                    mc_score=mc_score,
                    oe_score=oe_score,
                    cost_usd=response.cost_usd,
                    num_turns=response.num_turns,
                    attempts=response.attempts,
                )
            except Exception as e:  # noqa: BLE001 — isolate failures per question
                print(f"  {q['id']}: ERROR — {e}", file=sys.stderr)
                return QuestionResult(
                    question_id=q["id"],
                    question_type=q_type,
                    raw_response=f"ERROR: {e}",
                    tool_calls=[],
                    latency_seconds=0,
                    attempts=max_attempts,
                )

        sr.results = list(await asyncio.gather(*(run_one(q) for q in questions)))

        # Print system summary
        s = sr.summary()
        print(f"\n  Summary: MC={s['mc_correct']}/{s['mc_total']} ({s['mc_accuracy']:.0%})", file=sys.stderr)
        if s["oe_total"]:
            print(f"           OE avg={s['oe_avg_normalized']:.0%}", file=sys.stderr)
        print(f"           Avg latency={s['avg_latency']}s, Avg tools={s['avg_tool_calls']}", file=sys.stderr)

        all_system_results[system_name] = sr

    completed = datetime.now(timezone.utc).isoformat()

    # Build JSON-serializable output
    output = {
        "metadata": {
            "started_at": started,
            "completed_at": completed,
            "question_count": len(questions),
            "systems": systems,
        },
        "systems": {},
    }

    for name, sr in all_system_results.items():
        output["systems"][name] = {
            "config": sr.config,
            "summary": sr.summary(),
            "results": [_serialize_result(r) for r in sr.results],
        }

    return output


def _serialize_result(r: QuestionResult) -> dict:
    d = {
        "question_id": r.question_id,
        "question_type": r.question_type,
        "raw_response": r.raw_response,
        "tool_calls": r.tool_calls,
        "latency_seconds": round(r.latency_seconds, 2),
        "attempts": r.attempts,
    }
    if r.mc_score:
        d["mc_score"] = asdict(r.mc_score)
    if r.oe_score:
        d["oe_score"] = asdict(r.oe_score)
    if r.cost_usd is not None:
        d["cost_usd"] = r.cost_usd
    if r.num_turns is not None:
        d["num_turns"] = r.num_turns
    return d
