"""FastAPI app: POST /solve, POST /solve/stream (SSE), GET /health, GET /examples, GET /eval/latest.

Run locally:  uvicorn app.main:app --reload --port 8000   (from backend/)
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import RateLimiter, Settings, SpendGuard, clamp, get_settings
from .graph import build_graph, run_blocking, run_streaming
from .llm import make_llm
from .sql_tools import db_ok


# ---------------------------------------------------------------- API models

class SolveRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    max_rounds: int | None = Field(default=None, ge=1, le=20)
    budget_usd: float | None = Field(default=None, gt=0, le=10)


class SolveResponse(BaseModel):
    final: str
    rounds: list[dict]
    num_rounds: int
    stop_reason: str
    tokens_used: int
    cost_usd: float
    accepted: bool
    error: str | None = None


FALLBACK_EXAMPLES = [
    {"question": "How many customers are in Germany?", "kind": "easy"},
    {"question": "Total revenue from shipped orders in 2025", "kind": "multi-round"},
    {"question": "What is the cancellation rate per category as a percentage?", "kind": "hard"},
    {"question": "What is the average age of our customers?", "kind": "unsolvable"},
]


# ---------------------------------------------------------------- app factory

def create_app(settings: Settings | None = None, llm=None) -> FastAPI:
    """Tests call create_app(settings, FakeLLM(...)); production uses the module-level `app`."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        s = settings or get_settings()
        app.state.settings = s
        app.state.graph = build_graph(llm or make_llm(s), s)  # built once, reused per request
        app.state.limiter = RateLimiter(s.rate_limit_per_min)
        app.state.spend = SpendGuard(s.daily_spend_cap_usd)
        print("🚀 ~ lifespan ~ app.state:", app.state.graph)
        yield

    app = FastAPI(title="NL→SQL draft-and-critique loop", lifespan=lifespan)

    def client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for")
        return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")

    def admit(request: Request) -> None:
        if not request.app.state.limiter.allow(client_ip(request)):
            raise HTTPException(429, "Too many requests, try again in a minute.")
        if not request.app.state.spend.can_spend():
            raise HTTPException(503, "Daily demo budget used up. Try again tomorrow.")

    @app.get("/health")
    def health(request: Request):
        s: Settings = request.app.state.settings
        ok = db_ok(s.db_path)
        body = {"status": "ok" if ok else "degraded", "db": ok, "provider": s.llm_provider,
                "model": s.llm_model, "version": s.version}
        return JSONResponse(body, status_code=200 if ok else 503)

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
                        break  # closing the generator cancels the in-flight LLM call -> no more spend
                    if event["type"] == "run_finished":
                        request.app.state.spend.add(event.get("cost_usd", 0.0))
                    yield f"event: {event['type']}\ndata: {json.dumps(event, default=str)}\n\n"
            finally:
                await events.aclose()

        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/examples")
    def examples(request: Request):
        path = Path(request.app.state.settings.eval_dir) / "requests.yaml"
        if not path.exists():
            return FALLBACK_EXAMPLES
        data = yaml.safe_load(path.read_text()) or {}
        items = data.get("requests", []) + data.get("demo", [])
        return [{"question": i["question"], "kind": i.get("difficulty") or i.get("kind", "")} for i in items]

    @app.get("/eval/latest")
    def eval_latest(request: Request):
        path = Path(request.app.state.settings.eval_dir) / "results.json"
        if not path.exists():
            raise HTTPException(404, "No eval results yet. Run: python eval/run_eval.py")
        return json.loads(path.read_text())

    return app


app = create_app()