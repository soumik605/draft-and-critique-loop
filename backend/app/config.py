"""Settings, token -> USD cost, request limits (clamp, rate limit, daily spend cap)."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- LLM ---
    llm_provider: str = "google"          # google | openai | anthropic | fake
    llm_model: str = "gemini-3.1-flash-lite"  # generator model (free tier on Google AI Studio)
    judge_model: str | None = None        # critic model (defaults to llm_model)
    google_api_key: str | None = None     # Google AI Studio key: https://aistudio.google.com/apikey
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    temperature: float | None = 0.0       # set empty for models that reject temperature
    max_output_tokens: int = 600          # caps per-call cost -> budget projection stays honest
    llm_timeout_s: float = 30.0

    # Prices per 1M tokens. PLACEHOLDERS: copy the real numbers from your provider's pricing page.
    price_input_per_mtok: float = 0.15
    price_output_per_mtok: float = 0.60

    # --- Loop limits ---
    max_rounds: int = 4
    max_rounds_ceiling: int = 6           # hard ceiling for per-request overrides
    budget_usd: float = 0.02
    budget_ceiling_usd: float = 0.05
    accept_score: float = 8.0
    run_timeout_s: float = 120.0

    # --- Public-endpoint protection ---
    daily_spend_cap_usd: float = 2.0
    rate_limit_per_min: int = 10

    # --- Data ---
    db_path: str = "data/shop.db"
    eval_dir: str = "eval"
    sql_timeout_s: float = 2.0
    max_fetch_rows: int = 200             # rows fetched for checks
    preview_rows: int = 10                # rows shown to judge + UI
    today: str = "2025-12-31"             # pinned "today" so relative dates are reproducible

    version: str = "0.1.0"


@lru_cache
def get_settings() -> Settings:
    return Settings()


# ---------------------------------------------------------------- cost

@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)


def usage_to_usd(u: Usage, s: Settings) -> float:
    return (u.input_tokens * s.price_input_per_mtok + u.output_tokens * s.price_output_per_mtok) / 1_000_000


# ---------------------------------------------------------------- limits

def clamp(max_rounds: int | None, budget_usd: float | None, s: Settings) -> tuple[int, float]:
    """Per-request overrides are allowed (handy for the demo) but never above the server ceilings."""
    rounds = min(max_rounds or s.max_rounds, s.max_rounds_ceiling)
    budget = min(budget_usd or s.budget_usd, s.budget_ceiling_usd)
    return max(rounds, 1), budget


class RateLimiter:
    """Sliding-window limiter per client IP (in memory; fine for one container)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


class SpendGuard:
    """Global daily spend cap so a public URL can't drain the API key."""

    def __init__(self, cap_usd: float):
        self.cap = cap_usd
        self.day = date.today()
        self.spent = 0.0
        self.lock = threading.Lock()

    def _roll(self) -> None:
        if date.today() != self.day:
            self.day, self.spent = date.today(), 0.0

    def can_spend(self) -> bool:
        with self.lock:
            self._roll()
            return self.spent < self.cap

    def add(self, usd: float) -> None:
        with self.lock:
            self._roll()
            self.spent += usd