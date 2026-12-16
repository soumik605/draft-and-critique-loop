"""Token usage and what it costs."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


def usage_to_usd(u: Usage, s: Settings) -> float:
    return (u.input_tokens * s.price_input_per_mtok + u.output_tokens * s.price_output_per_mtok) / 1_000_000
