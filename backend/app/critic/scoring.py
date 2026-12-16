"""Score a round and decide whether to accept it."""
from __future__ import annotations

from .issues import Issue

SEVERITY_PENALTY = {"blocker": 6.0, "major": 3.0, "minor": 1.0}


def score_and_accept(issues: list[Issue], exec_ok: bool, accept_score: float) -> tuple[float, bool]:
    """10 minus a penalty per issue (at most 3 if the query failed). Accept only clean, working queries."""
    score = 10.0 - sum(SEVERITY_PENALTY[i.severity] for i in issues)
    if not exec_ok:
        score = min(score, 3.0)
    score = max(0.0, min(10.0, score))
    serious = any(i.severity in ("blocker", "major") for i in issues)
    return score, exec_ok and not serious and score >= accept_score
