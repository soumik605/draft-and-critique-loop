"""What the critic reports: structured issues, and the shape the LLM judge must answer in."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

IssueCode = Literal[
    # from running the query / the safety guard
    "SYNTAX_ERROR", "UNKNOWN_TABLE", "UNKNOWN_COLUMN", "AMBIGUOUS_COLUMN", "EXECUTION_ERROR",
    "TIMEOUT", "UNSAFE_STATEMENT", "MULTIPLE_STATEMENTS",
    # from the free checks
    "EMPTY_RESULT", "INTEGER_DIVISION", "SELECT_STAR", "DUPLICATE_ROWS", "ALL_NULL_COLUMN",
    # from the LLM judge
    "WRONG_JOIN", "JOIN_FANOUT", "MISSING_FILTER", "WRONG_FILTER", "WRONG_AGGREGATION",
    "WRONG_GROUPING", "MISSING_ORDER_LIMIT", "WRONG_OUTPUT_COLUMNS", "WRONG_DATE_LOGIC",
    "AMBIGUOUS_QUESTION", "UNANSWERABLE", "OTHER",
]
Severity = Literal["blocker", "major", "minor"]


class Issue(BaseModel):
    code: IssueCode
    severity: Severity
    message: str
    location: str | None = None
    suggested_fix: str | None = None
    source: Literal["execution", "check", "judge"] = "judge"


# What the LLM judge returns. Every field is required, so it works with strict structured output.
class JudgeIssue(BaseModel):
    code: IssueCode = Field(description="Most specific issue code")
    severity: Severity = Field(description="blocker = wrong answer; major = likely wrong; minor = style/robustness")
    message: str = Field(description="What is wrong, in one sentence")
    location: str | None = Field(description="Clause or expression, e.g. 'WHERE status' or 'o.total'")
    suggested_fix: str | None = Field(description="Concrete change to make, or null")


class Judgement(BaseModel):
    issues: list[JudgeIssue] = Field(description="Empty list if the query fully answers the question")
    summary: str = Field(description="One sentence overall verdict")
