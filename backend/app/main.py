"""HTTP API: POST /solve, POST /solve/stream (SSE), GET /health, GET /examples.

Run locally (from backend/):  uvicorn app.main:app --reload --port 8000
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .api_models import SolveRequest, SolveResponse
from .config import Settings, get_settings
from .db import Database
from .graph import build_graph
from .limits import RateLimiter, SpendGuard, clamp
from .llm import make_llm
from .runner import run_blocking, run_streaming
from .seed import ensure_database

EXAMPLES = [
    {"question": "How many customers are in Germany?", "kind": "easy"},
    {"question": "Total revenue from shipped orders in 2025", "kind": "multi-round"},
    {"question": "What is the cancellation rate per category as a percentage?", "kind": "hard"},
    {"question": "What is the average age of our customers?", "kind": "unsolvable"},
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    app.state.settings = s
    app.state.db = Database(ensure_database(s.db_path))
    app.state.graph = build_graph(make_llm(s), app.state.db, s)  # built once, reused for every request
    app.state.limiter = RateLimiter(s.rate_limit_per_min)
    app.state.spend = SpendGuard(s.daily_spend_cap_usd)
    yield


app = FastAPI(title="NL→SQL draft-and-critique loop", lifespan=lifespan)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def admit(request: Request) -> None:
    """Per-IP rate limit and the daily spend cap, checked before any LLM call."""
    if not request.app.state.limiter.allow(client_ip(request)):
        raise HTTPException(429, "Too many requests, try again in a minute.")
    if not request.app.state.spend.can_spend():
        raise HTTPException(503, "Daily demo budget used up. Try again tomorrow.")


@app.get("/health")
def health(request: Request):
    s: Settings = request.app.state.settings
    ok = request.app.state.db.ping()
    body = {"status": "ok" if ok else "degraded", "db": ok, "provider": s.llm_provider,
            "model": s.llm_model, "version": s.version}
    return JSONResponse(body, status_code=200 if ok else 503)


@app.get("/examples")
def examples():
    return EXAMPLES


@app.post("/solve", response_model=SolveResponse)
async def solve(req: SolveRequest, request: Request):
    admit(request)
    s: Settings = request.app.state.settings
    max_rounds, budget = clamp(req.max_rounds, req.budget_usd, s)
    result = await run_blocking(request.app.state.graph, req.question, max_rounds, budget, s.run_timeout_s)
    request.app.state.spend.add(result.get("cost_usd", 0.0))
    return result


@app.post("/solve/stream")
async def solve_stream(req: SolveRequest, request: Request):
    admit(request)
    s: Settings = request.app.state.settings
    max_rounds, budget = clamp(req.max_rounds, req.budget_usd, s)

    async def sse():
        events = run_streaming(request.app.state.graph, req.question, max_rounds, budget, s.run_timeout_s)
        try:
            async for event in events:
                if await request.is_disconnected():
                    break  # closing the generator cancels the in-flight LLM call: no more spend
                if event["type"] == "run_finished":
                    request.app.state.spend.add(event.get("cost_usd", 0.0))
                yield f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"
        finally:
            await events.aclose()

    return StreamingResponse(sse(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
