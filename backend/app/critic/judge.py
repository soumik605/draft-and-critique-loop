"""The LLM judge: asks the model whether the query answers the question."""
from __future__ import annotations

from ..cost import Usage
from ..db import QueryResult
from ..prompts import judge_prompt
from .issues import Issue


async def llm_judge(llm, question: str, schema: str, sql: str, result: QueryResult, preview_rows: int,
                    today: str) -> tuple[list[Issue], Usage, str]:
    """(issues, usage, one-line summary). A broken judge reports an issue: it must never silently accept."""
    system, user = judge_prompt(question, schema, sql, result, preview_rows, today)
    try:
        judgement, usage = await llm.judge(system, user)
    except Exception as e:
        return [Issue(code="OTHER", severity="major", source="judge",
                      message=f"Judge failed: {type(e).__name__}")], Usage(), "judge error"
    issues = [Issue(**ji.model_dump(), source="judge") for ji in judgement.issues]
    return issues, usage, judgement.summary
