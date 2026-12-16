"""The draft-and-critique loop as a LangGraph:  generate -> critique -> (generate again | finish).

This file only orchestrates. The work happens in prompts.py, llm.py, sql_analysis.py, db.py and critic/.
"""
from __future__ import annotations

import asyncio
import operator
from typing import Annotated, Any, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from .config import Settings
from .cost import Usage, usage_to_usd
from .critic.checks import execution_issue, result_checks
from .critic.hints import enrich_hints
from .critic.issues import Issue
from .critic.judge import llm_judge
from .critic.scoring import score_and_accept
from .db import Database, QueryResult
from .prompts import generate_prompt
from .sql_analysis import clean_sql, guard

BUDGET_GROWTH = 1.25  # prompts grow each round, so assume the next round costs 25% more than the last


# ---------------------------------------------------------------- state

class RoundRecord(TypedDict):
    round: int
    sql: str
    rationale: str
    exec_ok: bool
    error: str | None
    columns: list[str]
    preview: list[list]
    row_count: int
    issues: list[dict]
    hints: list[str]
    judge_summary: str
    score: float
    accept: bool
    tokens: int
    cost_usd: float


class SolveState(TypedDict, total=False):
    question: str
    max_rounds: int
    budget_usd: float
    round: int
    draft: str
    rationale: str
    round_usage: dict            # tokens and cost of the current round's draft
    critique: dict
    history: Annotated[list[RoundRecord], operator.add]  # each critique appends one record
    best: RoundRecord | None
    tokens_used: int
    cost_usd: float
    stop_reason: str | None
    final: str


def emit(event_type: str, **data: Any) -> None:
    """Send a live event to the stream (does nothing when not streaming)."""
    try:
        get_stream_writer()({"type": event_type, **data})
    except Exception:
        pass


async def read_schema(db: Database) -> str:
    return await asyncio.to_thread(lambda: db.schema_text)  # cached after the first read


# ---------------------------------------------------------------- node: write a draft

def make_generate(llm, db: Database, s: Settings):
    async def generate(state: SolveState) -> dict:
        r = state.get("round", 0) + 1
        emit("round_started", round=r)
        system, user = generate_prompt(state["question"], await read_schema(db), state.get("history", []), s.today)
        draft, usage = await llm.generate_sql(system, user)
        cost = usage_to_usd(usage, s)
        return {
            "round": r,
            "draft": clean_sql(draft.sql),
            "rationale": draft.rationale,
            "round_usage": {"tokens": usage.total, "cost_usd": cost},
            "tokens_used": state.get("tokens_used", 0) + usage.total,
            "cost_usd": state.get("cost_usd", 0.0) + cost,
        }
    return generate


# ---------------------------------------------------------------- node: critique the draft

def make_critique(llm, db: Database, s: Settings):
    async def critique(state: SolveState) -> dict:
        r, sql, question = state["round"], state["draft"], state["question"]

        # 1) run it for real (after the safety guard)
        result, issues = await execute(db, sql, r, s)

        # 2) free checks, then the LLM judge, only if it ran (an error message is feedback enough)
        judge_usage, summary = Usage(), ""
        if result.ok:
            issues += result_checks(question, sql, result)
            emit("judge_started", round=r)
            judge_issues, judge_usage, summary = await llm_judge(
                llm, question, await read_schema(db), sql, result, s.preview_rows, s.today)
            issues += judge_issues

        # 3) score and accept in code; hints from the database for the next round
        score, accept = score_and_accept(issues, result.ok, s.accept_score)
        hints = [] if accept else await asyncio.to_thread(enrich_hints, issues, sql, db, result.error)

        judge_cost = usage_to_usd(judge_usage, s)
        record: RoundRecord = {
            "round": r, "sql": sql, "rationale": state.get("rationale", ""),
            "exec_ok": result.ok, "error": result.error, "columns": result.columns,
            "preview": result.rows[: s.preview_rows], "row_count": result.row_count,
            "issues": [i.model_dump() for i in issues], "hints": hints, "judge_summary": summary,
            "score": score, "accept": accept,
            "tokens": state["round_usage"]["tokens"] + judge_usage.total,
            "cost_usd": state["round_usage"]["cost_usd"] + judge_cost,
        }
        best = state.get("best")
        return {
            "critique": {"accept": accept, "issues": record["issues"], "score": score},
            "history": [record],
            "best": record if best is None or rank(record) >= rank(best) else best,
            "tokens_used": state["tokens_used"] + judge_usage.total,
            "cost_usd": state["cost_usd"] + judge_cost,
        }
    return critique


async def execute(db: Database, sql: str, r: int, s: Settings) -> tuple[QueryResult, list[Issue]]:
    """The safety guard, then a read-only run. Returns the result and any blocker it caused."""
    blocked = guard(sql)
    if blocked:
        code, message = blocked
        result = QueryResult.failed(message)
        issues = [Issue(code=code, severity="blocker", message=message, source="execution")]
    else:
        emit("exec_started", round=r)
        result = await asyncio.to_thread(db.run, sql, s.sql_timeout_s, s.max_fetch_rows)
        issues = [] if result.ok else [execution_issue(result.error or "unknown error")]
    emit("exec_result", round=r, ok=result.ok, error=result.error, columns=result.columns,
         row_count=result.row_count, preview=result.rows[: s.preview_rows])
    return result, issues


def rank(rec: RoundRecord) -> tuple:
    """Which round is best: accepted, then ran, then score; a later round wins ties."""
    return rec["accept"], rec["exec_ok"], rec["score"], rec["round"]


# ---------------------------------------------------------------- node: finish

def finish(state: SolveState) -> dict:
    best = state.get("best")
    return {"final": best["sql"] if best else state.get("draft", ""),
            "stop_reason": decide_stop(state) or "error"}


def decide_stop(state: SolveState) -> str | None:
    """Why to stop now, or None to draft again."""
    if (state.get("critique") or {}).get("accept"):
        return "accepted"
    if state.get("round", 0) >= state["max_rounds"]:
        return "max_rounds"
    spent, budget = state.get("cost_usd", 0.0), state["budget_usd"]
    if spent >= budget:
        return "budget_exceeded"
    history = state.get("history") or []
    last_round_cost = history[-1]["cost_usd"] if history else 0.0
    if spent + last_round_cost * BUDGET_GROWTH > budget:
        return "budget_would_exceed"
    return None


# ---------------------------------------------------------------- wiring

def build_graph(llm, db: Database, s: Settings):
    g = StateGraph(SolveState)
    g.add_node("generate", make_generate(llm, db, s))
    g.add_node("critique", make_critique(llm, db, s))
    g.add_node("finish", finish)
    g.add_edge(START, "generate")
    g.add_edge("generate", "critique")
    g.add_conditional_edges("critique", lambda state: "finish" if decide_stop(state) else "generate",
                            {"generate": "generate", "finish": "finish"})
    g.add_edge("finish", END)
    return g.compile()
