"""The LangGraph loop: generate -> critique -> (generate | finish), plus the runners the API calls.

Sections:  state  ->  emit()  ->  nodes  ->  decide_stop  ->  build_graph  ->  run_streaming / run_blocking
This file only orchestrates; the real work lives in sql_tools.py, critic.py and llm.py.
"""
from __future__ import annotations

import asyncio
import operator
from typing import Annotated, Any, AsyncIterator, TypedDict

from langgraph.config import get_stream_writer
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, StateGraph

from .config import Settings, Usage, usage_to_usd
from .critic import (Issue, classify_sqlite_error, deterministic_checks, enrich_hints, llm_judge,
                     score_and_accept)
from .llm import build_generate_prompt
from .sql_tools import ExecResult, clean_sql, guard, run_sql, schema_text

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
    round_usage: dict
    critique: dict
    history: Annotated[list[RoundRecord], operator.add]  # each critique appends one record
    best: RoundRecord | None
    tokens_used: int
    cost_usd: float
    stop_reason: str | None
    final: str


# ---------------------------------------------------------------- live events

def emit(event_type: str, **data: Any) -> None:
    """Push a custom event to the stream. No-op when not streaming (tests, direct calls)."""
    try:
        get_stream_writer()({"type": event_type, **data})
    except Exception:
        pass


# ---------------------------------------------------------------- nodes

def make_generate(llm, s: Settings):
    async def generate(state: SolveState) -> dict:
        r = state.get("round", 0) + 1
        emit("round_started", round=r)
        system, user = build_generate_prompt(state["question"], schema_text(s.db_path),
                                             state.get("history", []), s.today)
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


def _rank(rec: RoundRecord) -> tuple:
    return (rec["accept"], rec["exec_ok"], rec["score"], rec["round"])  # later round wins ties


def make_critique(llm, s: Settings):
    async def critique(state: SolveState) -> dict:
        r, sql, question = state["round"], state["draft"], state["question"]
        issues: list[Issue] = []
        judge_usage = Usage()
        summary = ""
        res: ExecResult | None = None

        # 1) real check: guard, then execute on the read-only DB
        blocked = guard(sql)
        if blocked:
            issues.append(Issue(code=blocked[0], severity="blocker", message=blocked[1], source="execution"))
        else:
            emit("exec_started", round=r)
            res = await asyncio.to_thread(run_sql, sql, s.db_path, s.sql_timeout_s, s.max_fetch_rows)
            if not res.ok:
                issues.append(classify_sqlite_error(res.error or "unknown error"))
        exec_ok = bool(res and res.ok)
        error = (res.error if res else blocked[1]) if not exec_ok else None
        emit("exec_result", round=r, ok=exec_ok, error=error,
             columns=res.columns if exec_ok else [], row_count=res.row_count if exec_ok else 0,
             preview=res.rows[: s.preview_rows] if exec_ok else [])

        # 2) free checks + LLM judge, only if it ran (an error message is feedback enough)
        if exec_ok:
            issues += deterministic_checks(question, sql, res)
            emit("judge_started", round=r)
            j_issues, judge_usage, summary = await llm_judge(
                llm, question, schema_text(s.db_path), sql, res, s.preview_rows, s.today)
            issues += j_issues

        # 3) score + accept decided in code; hints for the next round
        score, accept = score_and_accept(issues, exec_ok, s.accept_score)
        hints = [] if accept else enrich_hints(issues, sql, s.db_path, error)

        judge_cost = usage_to_usd(judge_usage, s)
        record: RoundRecord = {
            "round": r, "sql": sql, "rationale": state.get("rationale", ""),
            "exec_ok": exec_ok, "error": error,
            "columns": res.columns if exec_ok else [],
            "preview": res.rows[: s.preview_rows] if exec_ok else [],
            "row_count": res.row_count if exec_ok else 0,
            "issues": [i.model_dump() for i in issues], "hints": hints, "judge_summary": summary,
            "score": score, "accept": accept,
            "tokens": state["round_usage"]["tokens"] + judge_usage.total,
            "cost_usd": state["round_usage"]["cost_usd"] + judge_cost,
        }
        best = state.get("best")
        return {
            "critique": {"accept": accept, "issues": record["issues"], "score": score},
            "history": [record],
            "best": record if best is None or _rank(record) >= _rank(best) else best,
            "tokens_used": state["tokens_used"] + judge_usage.total,
            "cost_usd": state["cost_usd"] + judge_cost,
        }
    return critique


def finish(state: SolveState) -> dict:
    best = state.get("best")
    return {"final": best["sql"] if best else state.get("draft", ""),
            "stop_reason": decide_stop(state) or "error"}


# ---------------------------------------------------------------- stopping rules (pure, easy to test)

def decide_stop(state: SolveState) -> str | None:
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


def route_after_critique(state: SolveState) -> str:
    return "finish" if decide_stop(state) else "generate"


# ---------------------------------------------------------------- wiring

def build_graph(llm, s: Settings):
    g = StateGraph(SolveState)
    g.add_node("generate", make_generate(llm, s))
    g.add_node("critique", make_critique(llm, s))
    g.add_node("finish", finish)
    g.add_edge(START, "generate")
    g.add_edge("generate", "critique")
    g.add_conditional_edges("critique", route_after_critique, {"generate": "generate", "finish": "finish"})
    g.add_edge("finish", END)
    return g.compile()


# ---------------------------------------------------------------- runners (the only thing main.py calls)

def initial_state(question: str, max_rounds: int, budget_usd: float) -> SolveState:
    return {"question": question, "max_rounds": max_rounds, "budget_usd": budget_usd, "round": 0,
            "history": [], "best": None, "critique": {}, "tokens_used": 0, "cost_usd": 0.0,
            "stop_reason": None}


def to_response(state: dict, stop_reason: str | None = None) -> dict:
    reason = stop_reason or state.get("stop_reason") or "error"
    best = state.get("best")
    return {
        "final": state.get("final") or (best["sql"] if best else state.get("draft", "")),
        "rounds": state.get("history", []),
        "num_rounds": state.get("round", 0),
        "stop_reason": reason,
        "tokens_used": state.get("tokens_used", 0),
        "cost_usd": round(state.get("cost_usd", 0.0), 6),
        "accepted": reason == "accepted",
    }


def _update_to_event(node: str, update: dict) -> dict | None:
    if node == "generate":
        return {"type": "draft_ready", "round": update["round"], "sql": update["draft"],
                "rationale": update.get("rationale", ""), "tokens_used": update["tokens_used"],
                "cost_usd": round(update["cost_usd"], 6)}
    if node == "critique":
        rec = update["history"][-1]
        return {"type": "critique_done", "round": rec["round"], "issues": rec["issues"],
                "hints": rec["hints"], "judge_summary": rec["judge_summary"], "score": rec["score"],
                "accept": rec["accept"], "round_tokens": rec["tokens"],
                "round_cost_usd": round(rec["cost_usd"], 6), "tokens_used": update["tokens_used"],
                "cost_usd": round(update["cost_usd"], 6)}
    return None  # "finish" is reported as run_finished below


async def run_streaming(graph, question: str, max_rounds: int, budget_usd: float,
                        timeout_s: float) -> AsyncIterator[dict]:
    """Yield UI events while the graph runs. ALWAYS ends with exactly one run_finished event."""
    state = initial_state(question, max_rounds, budget_usd)
    latest: dict = dict(state)
    override: str | None = None
    error: str | None = None
    yield {"type": "run_started", "question": question, "max_rounds": max_rounds, "budget_usd": budget_usd}
    try:
        async with asyncio.timeout(timeout_s):
            async for mode, chunk in graph.astream(
                    state, config={"recursion_limit": 2 * max_rounds + 4},
                    stream_mode=["updates", "custom", "values"]):
                if mode == "values":
                    latest = chunk
                elif mode == "custom":
                    yield chunk
                else:
                    for node, update in chunk.items():
                        event = _update_to_event(node, update or {})
                        if event:
                            yield event
    except TimeoutError:
        override = "timeout"
    except GraphRecursionError:
        override = "recursion_limit"
    except Exception as e:  # LLM/network failure: still end with a stop reason + best draft so far
        override, error = "error", f"{type(e).__name__}: {e}"
    result = to_response(latest, override)
    if error:
        result["error"] = error
    yield {"type": "run_finished", **result}


async def run_blocking(graph, question: str, max_rounds: int, budget_usd: float, timeout_s: float) -> dict:
    """Same code path as streaming; just keep the final event."""
    final: dict = {}
    async for event in run_streaming(graph, question, max_rounds, budget_usd, timeout_s):
        if event["type"] == "run_finished":
            final = {k: v for k, v in event.items() if k != "type"}
    return final