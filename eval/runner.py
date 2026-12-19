"""Evaluation runner — orchestrates questions across systems."""

import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from eval.scoring import MCScore, OpenEndedScore, judge_open_ended, score_mc
from eval.systems import ClaudeCodeDriver, DriverResponse, ExpertServiceDriver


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
    error: str | None = None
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

    @property
    def scored_mc_results(self) -> list[QuestionResult]:
        """MC results that actually received a score (i.e. the ask succeeded)."""
        return [r for r in self.mc_results if r.mc_score is not None]

    @property
    def errors(self) -> list[QuestionResult]:
        return [r for r in self.results if r.error is not None]

    def mc_accuracy(self) -> float:
        """Correct rate over *scored* MC results only.

        Questions whose transport failed (no score) or from which no answer
        could be extracted are not counted as wrong answers in the numerator,
        and failed asks are excluded from the denominator so a broken run is
        not reported as poor accuracy.
        """
        scored = self.scored_mc_results
        if not scored:
            return 0.0
        return sum(1 for r in scored if r.mc_score.correct) / len(scored)

    def summary(self) -> dict:
        mc = self.mc_results
        oe = self.oe_results
        scored_mc = self.scored_mc_results
        mc_correct = sum(1 for r in scored_mc if r.mc_score.correct)
        # Responses that arrived but yielded no extractable answer letter.
        mc_unanswered = sum(1 for r in scored_mc if r.mc_score.extracted is None)
        # Asks that failed entirely and were therefore never scored.
        mc_failed = len(mc) - len(scored_mc)

        oe_scores = [r.oe_score for r in oe if r.oe_score]
        oe_avg = (
            sum(s.total / s.total_max for s in oe_scores) / len(oe_scores)
            if oe_scores
            else 0.0
        )

        # Latency/tool statistics are only meaningful over successful asks.
        answered = [r for r in self.results if r.error is None]
        return {
            "mc_correct": mc_correct,
            "mc_total": len(scored_mc),
            "mc_unanswered": mc_unanswered,
            "mc_failed": mc_failed,
            "mc_accuracy": round(self.mc_accuracy(), 4),
            "oe_avg_normalized": round(oe_avg, 4),
            "oe_total": len(oe_scores),
            "errors": len(self.errors),
            "avg_latency": round(
                sum(r.latency_seconds for r in answered) / len(answered), 2
            )
            if answered
            else 0,
            "avg_tool_calls": round(
                sum(len(r.tool_calls) for r in answered) / len(answered), 2
            )
            if answered
            else 0,
        }


# Transport-level failures (timeouts, connection errors, non-2xx responses) are
# retried; a low score on a successful response is never retried.
MAX_ASK_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0


async def ask_with_retry(
    driver, question: str, max_attempts: int = MAX_ASK_ATTEMPTS
) -> tuple[DriverResponse | None, str | None]:
    """Ask a driver a question, retrying transport failures.

    Returns (response, error) — exactly one of the two is non-None.
    """
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return await driver.ask(question), None
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            if attempt < max_attempts:
                print(
                    f"attempt {attempt}/{max_attempts} failed ({last_error}), retrying",
                    file=sys.stderr,
                )
                await asyncio.sleep(RETRY_BACKOFF_SECONDS * attempt)
    return None, last_error


def load_questions(mc_path: Path | None, oe_path: Path | None) -> list[dict]:
    """Load questions from JSON files."""
    questions = []
    if mc_path and mc_path.exists():
        data = json.loads(mc_path.read_text())
        for q in data["questions"]:
            q["type"] = "mc"
            questions.append(q)
    if oe_path and oe_path.exists():
        data = json.loads(oe_path.read_text())
        for q in data["questions"]:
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


def get_driver(system_name: str, domain_id: str, base_url: str, aap_dir: str):
    """Create a driver for the given system name."""
    if system_name == "claude-code":
        return ClaudeCodeDriver(cwd=aap_dir)
    elif system_name == "expert-service-gemini":
        return ExpertServiceDriver(base_url, domain_id, "gemini-2.5-pro")
    elif system_name == "expert-service-claude":
        return ExpertServiceDriver(base_url, domain_id, "claude-sonnet-4-5@20250929")
    else:
        raise ValueError(f"Unknown system: {system_name}")


async def run_evaluation(
    systems: list[str],
    questions: list[dict],
    domain_id: str,
    base_url: str = "http://localhost:8000",
    aap_dir: str = "~/git/aap-expert",
    limit: int | None = None,
) -> dict:
    """Run all questions through all systems and score results."""
    if limit:
        questions = questions[:limit]

    started = datetime.now(timezone.utc).isoformat()
    all_system_results = {}

    for system_name in systems:
        driver = get_driver(system_name, domain_id, base_url, aap_dir)
        config = {"type": system_name}
        if isinstance(driver, ClaudeCodeDriver):
            config["cwd"] = driver.cwd
        else:
            config["model"] = driver.model

        sr = SystemResults(system_name=system_name, config=config)
        total = len(questions)

        print(f"\n{'='*60}", file=sys.stderr)
        print(f"System: {system_name} ({total} questions)", file=sys.stderr)
        print(f"{'='*60}", file=sys.stderr)

        for i, q in enumerate(questions, 1):
            q_type = q["type"]
            q_text = format_mc_question(q) if q_type == "mc" else q["text"]

            print(f"  [{i}/{total}] {q['id']}: ", end="", file=sys.stderr, flush=True)

            response, error = await ask_with_retry(driver, q_text)

            if response is None:
                # Transport failure: recorded out-of-band so it can never be
                # confused with a wrong answer downstream.
                print(f"ERROR after {MAX_ASK_ATTEMPTS} attempts — {error}", file=sys.stderr)
                sr.results.append(
                    QuestionResult(
                        question_id=q["id"],
                        question_type=q_type,
                        raw_response="",
                        tool_calls=[],
                        latency_seconds=0,
                        error=error,
                        attempts=MAX_ASK_ATTEMPTS,
                    )
                )
                continue

            # Score
            mc_score = None
            oe_score = None

            if q_type == "mc":
                mc_score = score_mc(q, response.text)
                if mc_score.correct:
                    status = "CORRECT"
                elif mc_score.extracted is None:
                    status = "NO ANSWER (nothing extractable)"
                else:
                    status = f"WRONG (got={mc_score.extracted}, expected={mc_score.expected})"
            else:
                try:
                    oe_score = await judge_open_ended(q, response.text)
                    status = f"score={oe_score.total}/{oe_score.total_max}"
                except Exception as e:
                    status = f"JUDGE ERROR — {e}"

            cost_str = f", ${response.cost_usd:.4f}" if response.cost_usd else ""
            print(
                f"{status} ({response.latency_seconds:.1f}s, {len(response.tool_calls)} tools{cost_str})",
                file=sys.stderr,
            )

            sr.results.append(
                QuestionResult(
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
            )

        # Print system summary
        s = sr.summary()
        print(f"\n  Summary: MC={s['mc_correct']}/{s['mc_total']} ({s['mc_accuracy']:.0%})", file=sys.stderr)
        if s["mc_unanswered"]:
            print(f"           MC unanswered={s['mc_unanswered']}", file=sys.stderr)
        if s["mc_failed"]:
            print(f"           MC failed asks={s['mc_failed']}", file=sys.stderr)
        if s["oe_total"]:
            print(f"           OE avg={s['oe_avg_normalized']:.0%}", file=sys.stderr)
        if s["errors"]:
            print(f"           Errors={s['errors']}", file=sys.stderr)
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
    if r.error is not None:
        d["error"] = r.error
        d["attempts"] = r.attempts
    if r.mc_score:
        d["mc_score"] = asdict(r.mc_score)
    if r.oe_score:
        d["oe_score"] = asdict(r.oe_score)
    if r.cost_usd is not None:
        d["cost_usd"] = r.cost_usd
    if r.num_turns is not None:
        d["num_turns"] = r.num_turns
    return d
