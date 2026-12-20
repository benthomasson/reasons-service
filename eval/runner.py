"""Evaluation runner — orchestrates questions across systems."""

import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from eval.scoring import MCScore, OpenEndedScore, judge_open_ended, score_mc
from eval.systems import (
    DEFAULT_TIMEOUT_SECONDS,
    ClaudeCodeDriver,
    DriverResponse,
    ExpertServiceDriver,
)

# Fault-tolerance defaults: how many times a driver call is attempted before
# the question is recorded as failed, and the base delay (seconds) for the
# exponential backoff between attempts.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_DELAY = 2.0
# Maximum number of questions executed concurrently per system.
DEFAULT_CONCURRENCY = 4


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


def _validate_question(q: dict, q_type: str, source: Path) -> None:
    """Validate a question dict against the contract the pipeline depends on.

    Raises ValueError with a pointer to the offending question so malformed
    inputs fail at load time instead of mid-evaluation.
    """
    where = f"{source.name}[{q.get('id', '<missing id>')}]"

    if not isinstance(q, dict):
        raise ValueError(f"{where}: question must be an object, got {type(q).__name__}")
    if not isinstance(q.get("id"), str) or not q["id"].strip():
        raise ValueError(f"{where}: 'id' must be a non-empty string")
    if not isinstance(q.get("text"), str) or not q["text"].strip():
        raise ValueError(f"{where}: 'text' must be a non-empty string")

    if q_type == "mc":
        choices = q.get("choices")
        if not isinstance(choices, dict) or not choices:
            raise ValueError(f"{where}: MC questions require a non-empty 'choices' mapping")
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in choices.items()):
            raise ValueError(f"{where}: 'choices' must map letters to strings")
        correct = q.get("correct")
        if not isinstance(correct, str) or not correct.strip():
            raise ValueError(f"{where}: MC questions require a non-empty 'correct' answer letter")
        if correct.strip().lower() not in {k.lower() for k in choices}:
            raise ValueError(
                f"{where}: 'correct' ({correct.strip()!r}) must be one of the choice keys "
                f"{sorted(choices)}"
            )
    elif q_type == "open_ended":
        rubric = q.get("rubric")
        if not isinstance(rubric, dict):
            raise ValueError(f"{where}: open-ended questions require a 'rubric' object")
        max_score = rubric.get("max_score", 10)
        if not isinstance(max_score, int) or max_score < 1:
            raise ValueError(f"{where}: rubric 'max_score' must be a positive integer")
    else:
        raise ValueError(f"{where}: unknown question type {q_type!r}")


def load_questions(mc_path: Path | None, oe_path: Path | None) -> list[dict]:
    """Load and validate questions from JSON files."""
    questions = []
    seen_ids: set[str] = set()
    if mc_path and mc_path.exists():
        data = json.loads(mc_path.read_text())
        for q in data["questions"]:
            _validate_question(q, "mc", mc_path)
            if q["id"] in seen_ids:
                raise ValueError(f"{mc_path.name}: duplicate question id {q['id']!r}")
            seen_ids.add(q["id"])
            q["type"] = "mc"
            questions.append(q)
    if oe_path and oe_path.exists():
        data = json.loads(oe_path.read_text())
        for q in data["questions"]:
            _validate_question(q, "open_ended", oe_path)
            if q["id"] in seen_ids:
                raise ValueError(f"{oe_path.name}: duplicate question id {q['id']!r}")
            seen_ids.add(q["id"])
            q["type"] = "open_ended"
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
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
):
    """Create a driver for the given system name."""
    if system_name == "claude-code":
        return ClaudeCodeDriver(cwd=aap_dir, timeout=timeout)
    elif system_name == "expert-service-gemini":
        return ExpertServiceDriver(base_url, domain_id, "gemini-2.5-pro", timeout=timeout)
    elif system_name == "expert-service-claude":
        return ExpertServiceDriver(base_url, domain_id, "claude-sonnet-4-5@20250929", timeout=timeout)
    else:
        raise ValueError(f"Unknown system: {system_name}")


async def ask_with_retries(
    driver,
    question_text: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delay: float = DEFAULT_RETRY_DELAY,
):
    """Ask a driver a question, retrying transient failures with backoff.

    Returns the DriverResponse on success. Raises the last exception after
    `max_attempts` failed attempts.
    """
    last_error = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await driver.ask(question_text)
        except Exception as e:  # noqa: BLE001 — any driver failure may be transient
            last_error = e
            if attempt < max_attempts:
                delay = retry_delay * (2 ** (attempt - 1))
                print(
                    f"attempt {attempt}/{max_attempts} failed ({e}); retrying in {delay:.1f}s",
                    file=sys.stderr,
                )
                await asyncio.sleep(delay)
    raise last_error


async def _process_question(
    driver,
    q: dict,
    index: int,
    total: int,
    max_attempts: int,
    retry_delay: float,
    semaphore: asyncio.Semaphore,
) -> QuestionResult:
    """Run one question through a driver with retries and score the response."""
    q_type = q["type"]
    q_text = format_mc_question(q) if q_type == "mc" else q["text"]

    async with semaphore:
        try:
            response = await ask_with_retries(driver, q_text, max_attempts, retry_delay)
        except Exception as e:
            print(f"  [{index}/{total}] {q['id']}: ERROR — {e}", file=sys.stderr)
            return QuestionResult(
                question_id=q["id"],
                question_type=q_type,
                raw_response=f"ERROR: {e}",
                tool_calls=[],
                latency_seconds=0,
            )

    # Score
    mc_score = None
    oe_score = None

    if q_type == "mc":
        mc_score = score_mc(q, response.text)
        status = "CORRECT" if mc_score.correct else f"WRONG (got={mc_score.extracted}, expected={mc_score.expected})"
    else:
        try:
            oe_score = await judge_open_ended(q, response.text)
            status = f"score={oe_score.total}/{oe_score.total_max}"
        except Exception as e:
            status = f"JUDGE ERROR — {e}"

    cost_str = f", ${response.cost_usd:.4f}" if response.cost_usd else ""
    print(
        f"  [{index}/{total}] {q['id']}: {status} "
        f"({response.latency_seconds:.1f}s, {len(response.tool_calls)} tools{cost_str})",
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
    )


async def run_evaluation(
    systems: list[str],
    questions: list[dict],
    domain_id: str,
    base_url: str = "http://localhost:8000",
    aap_dir: str = "~/git/aap-expert",
    limit: int | None = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    concurrency: int = DEFAULT_CONCURRENCY,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict:
    """Run all questions through all systems and score results.

    Questions within a system execute concurrently (bounded by `concurrency`)
    and each driver call is retried up to `max_attempts` times with
    exponential backoff before the question is recorded as failed. Each
    driver call is capped at `timeout` seconds.
    """
    if limit:
        questions = questions[:limit]

    started = datetime.now(timezone.utc).isoformat()
    all_system_results = {}

    for system_name in systems:
        driver = get_driver(system_name, domain_id, base_url, aap_dir, timeout=timeout)
        config = {"type": system_name}
        if isinstance(driver, ClaudeCodeDriver):
            config["cwd"] = driver.cwd
        else:
            config["model"] = driver.model

        sr = SystemResults(system_name=system_name, config=config)
        total = len(questions)

        print(f"\n{'='*60}", file=sys.stderr)
        print(
            f"System: {system_name} ({total} questions, concurrency={concurrency}, "
            f"max_attempts={max_attempts})",
            file=sys.stderr,
        )
        print(f"{'='*60}", file=sys.stderr)

        semaphore = asyncio.Semaphore(max(1, concurrency))
        tasks = [
            asyncio.create_task(
                _process_question(
                    driver, q, i, total, max_attempts, retry_delay, semaphore
                )
            )
            for i, q in enumerate(questions, 1)
        ]
        # Preserve question order regardless of completion order.
        sr.results = list(await asyncio.gather(*tasks))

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
