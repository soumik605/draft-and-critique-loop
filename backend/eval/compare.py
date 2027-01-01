"""Run the same 10 requests through single-shot and through the loop, grade both, write the table.

    cd backend
    ../.venv/bin/python -m eval.compare                 # both modes, all 10 requests
    ../.venv/bin/python -m eval.compare --only 3,6      # just some requests
    ../.venv/bin/python -m eval.compare --mode loop     # just one mode

Single-shot = one generate call with the same prompt and model, run once, no critic.
Loop = the full draft-and-critique graph with the configured MAX_ROUNDS and BUDGET_USD.
Writes eval/results.json (every detail) and eval/results.md (tables for the README).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from app.config import get_settings
from app.cost import usage_to_usd
from app.db import Database
from app.graph import build_graph
from app.llm import make_llm
from app.prompts import generate_prompt
from app.runner import run_blocking
from app.sql_analysis import clean_sql, guard

from .cases import CASES
from .grading import matches

OUT_DIR = Path(__file__).parent
RETRIES = 3  # the free Gemini tier sometimes answers 503 / times out: retry the whole request


# ---------------------------------------------------------------- the two ways to answer

async def single_shot(question: str, llm, db: Database, s) -> dict:
    system, user = generate_prompt(question, db.schema_text, [], s.today)
    draft, usage = await llm.generate_sql(system, user)
    return {"sql": clean_sql(draft.sql), "tokens": usage.total, "cost_usd": usage_to_usd(usage, s),
            "llm_calls": 1, "rounds": 1, "stop_reason": "single_shot", "accepted": None}


async def loop(question: str, graph, s) -> dict:
    out = await run_blocking(graph, question, s.max_rounds, s.budget_usd, s.run_timeout_s)
    if out["stop_reason"] == "error":
        raise RuntimeError(out.get("error") or "loop ended with an error")
    # one generate per round, plus one judge call for every round whose query ran
    calls = sum(1 + (1 if r["exec_ok"] else 0) for r in out["rounds"])
    round_log = [{"round": r["round"], "sql": r["sql"], "score": r["score"], "accept": r["accept"],
                  "issues": [f"{i['severity']} {i['code']}: {i['message']}" for i in r["issues"]]}
                 for r in out["rounds"]]
    return {"sql": out["final"], "tokens": out["tokens_used"], "cost_usd": out["cost_usd"],
            "llm_calls": calls, "rounds": out["num_rounds"], "stop_reason": out["stop_reason"],
            "accepted": out["accepted"], "round_log": round_log}


async def with_retries(make_attempt) -> dict:
    for attempt in range(1, RETRIES + 1):
        start = time.monotonic()
        try:
            result = await make_attempt()
            return {**result, "seconds": round(time.monotonic() - start, 1), "attempts": attempt}
        except Exception as e:
            if attempt == RETRIES:
                return {"sql": "", "tokens": 0, "cost_usd": 0.0, "llm_calls": 0, "rounds": 0,
                        "stop_reason": "error", "accepted": None, "seconds": 0.0, "attempts": attempt,
                        "error": f"{type(e).__name__}: {e}"[:300]}
            await asyncio.sleep(15 * attempt)


# ---------------------------------------------------------------- grading

DECLINE_WORDS = ("unanswerable", "cannot", "not available", "no data", "not possible")


def is_decline(rows: list[list]) -> bool:
    """A single row of text only, saying the question can't be answered."""
    if len(rows) != 1 or not all(isinstance(v, str) for v in rows[0]):
        return False
    text = " ".join(rows[0]).lower()
    return any(w in text for w in DECLINE_WORDS)

def grade(case: dict, answer: dict, db: Database, s) -> dict:
    """Run the answer's SQL and compare its rows with the reference query's rows."""
    sql = answer["sql"]
    blocked = guard(sql) if sql else ("EMPTY", "no SQL")
    result = None if blocked else db.run(sql, s.sql_timeout_s, s.max_fetch_rows)
    answer["result"] = (result.rows[:5] if result and result.ok else (result.error if result else blocked[1]))

    if case["expected_sql"] is None:
        # Unanswerable: right means not presenting a made-up number. That is an explicit decline
        # (a query that only returns text like 'Unanswerable'), a query that fails or returns nothing,
        # or, for the loop, the critic refusing to accept any draft.
        declined = result is None or not result.ok or result.row_count == 0 or is_decline(result.rows)
        critic_refused = answer["stop_reason"] not in ("single_shot", "accepted", "error")
        answer["correct"] = declined or critic_refused
        return answer

    expected = db.run(case["expected_sql"]).rows
    answer["correct"] = bool(result and result.ok and matches(expected, result.rows))
    return answer


# ---------------------------------------------------------------- report

def mark(answer: dict | None) -> str:
    if answer is None:
        return "–"
    if answer["stop_reason"] == "error":
        return "error"
    return "✅" if answer["correct"] else "❌"


def summary_rows(results: list[dict], mode: str) -> dict:
    answers = [r[mode] for r in results if r.get(mode)]
    n = len(answers) or 1
    return {
        "correct": f"{sum(a.get('correct', False) for a in answers)}/{len(answers)}",
        "llm_calls": sum(a["llm_calls"] for a in answers),
        "tokens": sum(a["tokens"] for a in answers),
        "cost": sum(a["cost_usd"] for a in answers),
        "avg_seconds": sum(a["seconds"] for a in answers) / n,
    }


def to_markdown(results: list[dict], model: str) -> str:
    lines = [f"Model: `{model}` · loop limits: MAX_ROUNDS and BUDGET_USD from config", "",
             "| # | Request | Trap | Single-shot | Loop | Loop rounds | Loop stop reason |",
             "|---|---|---|---|---|---|---|"]
    for r in results:
        lp = r.get("loop")
        lines.append(f"| {r['id']} | {r['question']} | {r['trap']} | {mark(r.get('single'))} | {mark(lp)} | "
                     f"{lp['rounds'] if lp else '–'} | {lp['stop_reason'] if lp else '–'} |")
    single, lp = summary_rows(results, "single"), summary_rows(results, "loop")
    lines += ["", "| | Single-shot | Loop |", "|---|---|---|"]
    lines.append(f"| Correct | {single['correct']} | {lp['correct']} |")
    lines.append(f"| LLM calls | {single['llm_calls']} | {lp['llm_calls']} |")
    lines.append(f"| Tokens | {single['tokens']:,} | {lp['tokens']:,} |")
    lines.append(f"| Estimated cost | ${single['cost']:.4f} | ${lp['cost']:.4f} |")
    lines.append(f"| Avg time per request | {single['avg_seconds']:.1f}s | {lp['avg_seconds']:.1f}s |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- main

async def main(mode: str, only: set[int] | None, pause: float) -> None:
    s = get_settings()
    db = Database(s.db_path)
    llm = make_llm(s)
    graph = build_graph(llm, db, s)
    cases = [c for c in CASES if only is None or c["id"] in only]
    results = []
    for case in cases:
        row = {k: case[k] for k in ("id", "question", "trap")}
        print(f"[{case['id']}] {case['question']}")
        if mode in ("both", "single"):
            row["single"] = grade(case, await with_retries(lambda: single_shot(case["question"], llm, db, s)), db, s)
            print(f"    single-shot: {mark(row['single'])}  {row['single'].get('error', '')}")
            await asyncio.sleep(pause)
        if mode in ("both", "loop"):
            row["loop"] = grade(case, await with_retries(lambda: loop(case["question"], graph, s)), db, s)
            print(f"    loop:        {mark(row['loop'])}  {row['loop']['rounds']} rounds, "
                  f"{row['loop']['stop_reason']}  {row['loop'].get('error', '')}")
            await asyncio.sleep(pause)
        results.append(row)

    (OUT_DIR / "results.json").write_text(json.dumps(results, indent=2, default=str))
    report = to_markdown(results, s.llm_model)
    (OUT_DIR / "results.md").write_text(report)
    print("\n" + report)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["both", "single", "loop"], default="both")
    ap.add_argument("--only", help="comma-separated request ids, e.g. 3,6")
    ap.add_argument("--pause", type=float, default=5.0, help="seconds between LLM runs (free-tier rate limits)")
    args = ap.parse_args()
    only = {int(x) for x in args.only.split(",")} if args.only else None
    asyncio.run(main(args.mode, only, args.pause))
