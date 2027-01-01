"""Request and response bodies of the HTTP API."""
from __future__ import annotations

from pydantic import BaseModel, Field


class SolveRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    max_rounds: int | None = Field(default=None, ge=1, le=20)        # capped by the server ceiling
    budget_usd: float | None = Field(default=None, gt=0, le=10)      # capped by the server ceiling


class SolveResponse(BaseModel):
    final: str
    rounds: list[dict]
    num_rounds: int
    stop_reason: str
    tokens_used: int
    cost_usd: float
    accepted: bool
    error: str | None = None
