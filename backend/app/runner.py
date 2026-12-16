"""Run the loop for one question and report progress as events (the API streams them to the UI).

Events, in order: run_started, then per round round_started, draft_ready, exec_started, exec_result,
judge_started, critique_done, and always exactly one run_finished at the end.
"""
from __future__ import annotations

import asyncio
from typing import AsyncIterator

from langgraph.errors import GraphRecursionError


async def run_streaming(graph, question: str, max_rounds: int, budget_usd: float,
                        timeout_s: float) -> AsyncIterator[dict]:
    state = {"question": question, "max_rounds": max_rounds, "budget_usd": budget_usd, "round": 0,
             "history": [], "best": None, "critique": {}, "tokens_used": 0, "cost_usd": 0.0, "stop_reason": None}
    latest: dict = dict(state)
    stop_reason = error = None
    yield {"type": "run_started", "question": question, "max_rounds": max_rounds, "budget_usd": budget_usd}
    try:
        async with asyncio.timeout(timeout_s):
            async for mode, chunk in graph.astream(state, config={"recursion_limit": 2 * max_rounds + 4},
                                                   stream_mode=["updates", "custom", "values"]):
                if mode == "values":      # full state after each step
                    latest = chunk
                elif mode == "custom":    # events sent with emit()
                    yield chunk
                else:                     # a node finished
                    for node, update in chunk.items():
                        event = node_event(node, update or {})
                        if event:
                            yield event
    except TimeoutError:
        stop_reason = "timeout"
    except GraphRecursionError:
        stop_reason = "recursion_limit"
    except Exception as e:  # LLM/network failure: still report a stop reason and the best draft so far
        stop_reason, error = "error", f"{type(e).__name__}: {e}"
    result = final_result(latest, stop_reason)
    if error:
        result["error"] = error
    yield {"type": "run_finished", **result}


async def run_blocking(graph, question: str, max_rounds: int, budget_usd: float, timeout_s: float) -> dict:
    """Same code path as streaming; only the final result is kept."""
    final: dict = {}
    async for event in run_streaming(graph, question, max_rounds, budget_usd, timeout_s):
        if event["type"] == "run_finished":
            final = {k: v for k, v in event.items() if k != "type"}
    return final


def node_event(node: str, update: dict) -> dict | None:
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
    return None  # "finish" is reported as run_finished


def final_result(state: dict, stop_reason: str | None = None) -> dict:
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
