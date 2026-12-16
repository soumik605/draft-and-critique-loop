"""Every prompt the model sees: one to write SQL, one to judge it. Each returns (system, user)."""
from __future__ import annotations

import json

from .db import QueryResult

GENERATE_SYSTEM = """You translate questions into SQL for a SQLite database.
Rules:
- Return exactly ONE read-only SELECT (CTEs allowed). SQLite dialect only.
- Use only tables and columns that exist in the schema.
- String comparisons are case-sensitive: use the exact values stored in the data.
- Dates are ISO TEXT 'YYYY-MM-DD'. Today is {today}.
- For ratios/percentages, avoid integer division (use 100.0 * a / b).
- For "top N"/"most"/"highest", use ORDER BY ... LIMIT N.
- Return only the columns the question asks for, with readable aliases."""

JUDGE_SYSTEM = """You are a strict SQL reviewer for a SQLite database.
Decide whether the SQL query correctly and completely answers the user's question.

Check, in order:
1. Filters: every condition in the question is applied (values, date ranges, statuses).
2. Aggregation and grouping: right function (SUM/COUNT/AVG), right GROUP BY.
3. Joins: correct keys, LEFT JOIN where rows without matches must be kept, no fan-out that inflates sums.
4. Output: exactly the columns the question asks for, sensible names.
5. Ordering/limits: ORDER BY + LIMIT for "top N" / "most" / "highest".
6. Plausibility of the result preview (e.g. ratios that are all 0, impossible totals).

Rules:
- Only report real problems. If the query is correct, return an empty issues list.
- Severity: blocker = answer is wrong; major = answer is probably wrong; minor = style only.
- If the question cannot be answered from this schema, report one UNANSWERABLE blocker.
- Do not rewrite the whole query; give a concrete suggested_fix per issue.
Today's date is {today}."""


# ---------------------------------------------------------------- write SQL

def generate_prompt(question: str, schema: str, history: list[dict], today: str) -> tuple[str, str]:
    """Round 1: question + schema. Later rounds add what went wrong last time, as structured sections."""
    system = GENERATE_SYSTEM.format(today=today)
    parts = [f"## Question\n{question}", f"## Schema\n{schema}"]
    if history:
        parts.append(_previous_attempts(history))
        parts += _feedback(history[-1])
    parts.append("Write the corrected SQL now." if history else "Write the SQL now.")
    return system, "\n\n".join(parts)


def _previous_attempts(history: list[dict]) -> str:
    lines = []
    for h in history:
        outcome = f"error: {h['error']}" if h.get("error") else f"ran, {h['row_count']} rows, score {h['score']:.0f}/10"
        lines.append(f"- Round {h['round']}: `{_one_line(h['sql'])}` -> {outcome}")
    return "## Previous attempts (do NOT repeat these)\n" + "\n".join(lines)


def _feedback(last: dict) -> list[str]:
    """The last critique as MUST FIX / SHOULD FIX lists, database facts, and what to keep."""
    must = [i for i in last["issues"] if i["severity"] in ("blocker", "major")]
    should = [i for i in last["issues"] if i["severity"] == "minor"]
    sections = []
    if must:
        sections.append("## MUST FIX\n" + _numbered(must))
    if should:
        sections.append("## SHOULD FIX\n" + _numbered(should))
    if last.get("hints"):
        sections.append("## Facts from the database\n" + "\n".join(f"- {h}" for h in last["hints"]))
    if last.get("exec_ok"):
        sections.append("## Keep\nThe last query ran. Keep what is correct; change only what the issues require.")
    return sections


def _numbered(issues: list[dict]) -> str:
    lines = []
    for n, i in enumerate(issues, 1):
        location = f" @ {i['location']}" if i.get("location") else ""
        fix = f"\n   Fix: {i['suggested_fix']}" if i.get("suggested_fix") else ""
        lines.append(f"{n}. [{i['code']}{location}] {i['message']}{fix}")
    return "\n".join(lines)


def _one_line(sql: str, max_len: int = 220) -> str:
    s = " ".join(sql.split())
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


# ---------------------------------------------------------------- judge SQL

def judge_prompt(question: str, schema: str, sql: str, result: QueryResult, preview_rows: int,
                 today: str) -> tuple[str, str]:
    preview = {"columns": result.columns, "rows": result.rows[:preview_rows],
               "row_count": result.row_count, "truncated": result.truncated}
    user = (f"## Question\n{question}\n\n## Schema\n{schema}\n\n## SQL\n```sql\n{sql}\n```\n\n"
            f"## Result preview\n{json.dumps(preview, default=str)}")
    return JUDGE_SYSTEM.format(today=today), user
