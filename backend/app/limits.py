"""Protection for a public endpoint: per-request ceilings, a per-IP rate limit, and a daily spend cap."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from datetime import date

from .config import Settings


def clamp(max_rounds: int | None, budget_usd: float | None, s: Settings) -> tuple[int, float]:
    """Requests may override rounds and budget, but never above the server ceilings."""
    rounds = min(max_rounds or s.max_rounds, s.max_rounds_ceiling)
    budget = min(budget_usd or s.budget_usd, s.budget_ceiling_usd)
    return max(rounds, 1), budget


class RateLimiter:
    """Sliding one-minute window per client IP (in memory; fine for one container)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            hits = self.hits[key]
            while hits and now - hits[0] > 60:
                hits.popleft()
            if len(hits) >= self.per_minute:
                return False
            hits.append(now)
            return True


class SpendGuard:
    """Global daily spend cap, so a public URL can't drain the API key."""

    def __init__(self, cap_usd: float):
        self.cap = cap_usd
        self.day = date.today()
        self.spent = 0.0
        self.lock = threading.Lock()

    def _reset_if_new_day(self) -> None:
        if date.today() != self.day:
            self.day, self.spent = date.today(), 0.0

    def can_spend(self) -> bool:
        with self.lock:
            self._reset_if_new_day()
            return self.spent < self.cap

    def add(self, usd: float) -> None:
        with self.lock:
            self._reset_if_new_day()
            self.spent += usd
