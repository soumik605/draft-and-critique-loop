"""The critic: structured issues, deterministic checks, LLM judge, scoring, and prompt enrichment.

Order inside one critique (called from graph.py):
    guard -> run_sql -> classify_sqlite_error / deterministic_checks -> llm_judge -> score_and_accept -> enrich_hints
`accept` is decided HERE in code, never by the LLM alone: a query that fails to run can never be accepted.
"""
from __future__ import annotations

import json
import re
from typing import Literal, Protocol

import sqlglot
from pydantic import BaseModel, Field
from sqlglot import exp

from .config import Usage
from .sql_tools import ExecResult, alias_map, distinct_values, string_filter_columns, table_columns

IssueCode = Literal[
    # from execution / guard
    "SYNTAX_ERROR", "UNKNOWN_TABLE", "UNKNOWN_COLUMN", "AMBIGUOUS_COLUMN", "EXECUTION_ERROR",
    "TIMEOUT", "UNSAFE_STATEMENT", "MULTIPLE_STATEMENTS",
    # from deterministic checks
    "EMPTY_RESULT", "INTEGER_DIVISION", "SELECT_STAR", "DUPLICATE_ROWS", "ALL_NULL_COLUMN",
    # from the LLM judge
    "WRONG_JOIN", "JOIN_FANOUT", "MISSING_FILTER", "WRONG_FILTER", "WRONG_AGGREGATION",
    "WRONG_GROUPING", "MISSING_ORDER_LIMIT", "WRONG_OUTPUT_COLUMNS", "WRONG_DATE_LOGIC",
    "AMBIGUOUS_QUESTION", "UNANSWERABLE", "OTHER",
]
Severity = Literal["blocker", "major", "minor"]
SEVERITY_PENALTY = {"blocker": 6.0, "major": 3.0, "minor": 1.0}


class Issue(BaseModel):
    code: IssueCode
    severity: Severity
    message: str
    location: str | None = None
    suggested_fix: str | None = None
    source: Literal["execution", "check", "judge"] = "judge"


# --- what the LLM judge must return (all fields required -> works with strict structured output)
class JudgeIssue(BaseModel):
    code: IssueCode = Field(description="Most specific issue code")
    severity: Severity = Field(description="blocker = wrong answer; major = likely wrong; minor = style/robustness")
    message: str = Field(description="What is wrong, in one sentence")
    location: str | None = Field(description="Clause or expression, e.g. 'WHERE status' or 'o.total'")
    suggested_fix: str | None = Field(description="Concrete change to make, or null")


class Judgement(BaseModel):
    issues: list[JudgeIssue] = Field(description="Empty list if the query fully answers the question")
    summary: str = Field(description="One sentence overall verdict")


class JudgeLLM(Protocol):
    async def judge(self, system: str, user: str) -> tuple[Judgement, Usage]: ...


# ---------------------------------------------------------------- execution errors -> issues

def classify_sqlite_error(error: str) -> Issue:
    e = error.lower()
    if "no such column" in e:
        code = "UNKNOWN_COLUMN"
    elif "no such table" in e:
        code = "UNKNOWN_TABLE"
    elif "ambiguous column" in e:
        code = "AMBIGUOUS_COLUMN"
    elif "syntax error" in e or "incomplete input" in e:
        code = "SYNTAX_ERROR"
    elif "timed out" in e or "interrupted" in e:
        code = "TIMEOUT"
    else:
        code = "EXECUTION_ERROR"
    return Issue(code=code, severity="blocker", message=f"SQLite error: {error}", source="execution")


# ---------------------------------------------------------------- deterministic checks (free, no LLM)

def _has_float_guard(node: exp.Expression) -> bool:
    for lit in node.find_all(exp.Literal):
        if not lit.is_string and "." in lit.this:
            return True
    for cast in node.find_all(exp.Cast):
        if cast.to.this in (exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.DECIMAL):
            return True
    return False


def _integer_division(sql: str) -> bool:
    """COUNT(...) / COUNT(...) style division with no 1.0 or CAST -> SQLite truncates to an integer."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return False
    for div in tree.find_all(exp.Div):
        if (div.this.find(exp.Count) or div.expression.find(exp.Count)) and not _has_float_guard(div):
            return True
    return False


def deterministic_checks(question: str, sql: str, res: ExecResult) -> list[Issue]:
    issues: list[Issue] = []
    upper = sql.upper()

    cells = [v for r in res.rows for v in r]
    int_div = _integer_division(sql)
    if res.row_count == 0:
        issues.append(Issue(code="EMPTY_RESULT", severity="major", source="check",
                            message="The query returned no rows. Check filter values (case, spelling) and joins."))
    elif res.row_count == 1 and cells and not int_div and all(v is None or v == 0 for v in cells):
        # SUM/COUNT/AVG over zero matching rows gives one row of NULL/0 instead of an empty result
        issues.append(Issue(code="EMPTY_RESULT", severity="major", source="check",
                            message="The aggregate returned only NULL/0, so the filters probably matched no rows. "
                                    "Check filter values (case, spelling) and date logic."))
    if int_div:
        issues.append(Issue(code="INTEGER_DIVISION", severity="major", source="check",
                            message="COUNT/COUNT division is integer division in SQLite and truncates to 0 or 1.",
                            suggested_fix="Multiply by 1.0 (or 100.0 for a percentage) before dividing."))
    if re.search(r"SELECT\s+(DISTINCT\s+)?\*", upper):
        issues.append(Issue(code="SELECT_STAR", severity="minor", source="check",
                            message="SELECT * returns columns the question did not ask for."))
    if res.row_count > 1:
        if len({tuple(r) for r in res.rows}) < len(res.rows) and "DISTINCT" not in upper and "GROUP BY" not in upper:
            issues.append(Issue(code="DUPLICATE_ROWS", severity="minor", source="check",
                                message="Result has duplicate rows; a join may be fanning out."))
        for i, col in enumerate(res.columns):
            if all(r[i] is None for r in res.rows):
                issues.append(Issue(code="ALL_NULL_COLUMN", severity="minor", source="check", location=col,
                                    message=f"Column '{col}' is NULL in every row; check the join or expression."))
    m = re.search(r"\b(top|first|best|highest|lowest|most|least)\s+(\d+)\b", question, re.I)
    if m and "LIMIT" not in upper:
        issues.append(Issue(code="MISSING_ORDER_LIMIT", severity="major", source="check",
                            message=f"The question asks for {m.group(0)!r} but the query has no LIMIT.",
                            suggested_fix=f"ORDER BY the ranking expression and LIMIT {m.group(2)}."))
    return issues


# ---------------------------------------------------------------- LLM judge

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


def build_judge_prompt(question: str, schema: str, sql: str, res: ExecResult,
                       preview_rows: int, today: str) -> tuple[str, str]:
    preview = {"columns": res.columns, "rows": res.rows[:preview_rows],
               "row_count": res.row_count, "truncated": res.truncated}
    user = (f"## Question\n{question}\n\n## Schema\n{schema}\n\n## SQL\n```sql\n{sql}\n```\n\n"
            f"## Result preview\n{json.dumps(preview, default=str)}")
    return JUDGE_SYSTEM.format(today=today), user


async def llm_judge(llm: JudgeLLM, question: str, schema: str, sql: str, res: ExecResult,
                    preview_rows: int = 10, today: str = "") -> tuple[list[Issue], Usage, str]:
    system, user = build_judge_prompt(question, schema, sql, res, preview_rows, today)
    try:
        judgement, usage = await llm.judge(system, user)
    except Exception as e:  # a broken judge must never silently accept
        return [Issue(code="OTHER", severity="major", source="judge",
                      message=f"Judge failed: {type(e).__name__}")], Usage(), "judge error"
    issues = [Issue(**ji.model_dump(), source="judge") for ji in judgement.issues]
    return issues, usage, judgement.summary


# ---------------------------------------------------------------- scoring

def score_and_accept(issues: list[Issue], exec_ok: bool, accept_score: float) -> tuple[float, bool]:
    score = 10.0 - sum(SEVERITY_PENALTY[i.severity] for i in issues)
    if not exec_ok:
        score = min(score, 3.0)
    score = max(0.0, min(10.0, score))
    has_serious = any(i.severity in ("blocker", "major") for i in issues)
    return score, exec_ok and not has_serious and score >= accept_score


# ---------------------------------------------------------------- enrichment (stretch goal)

def enrich_hints(issues: list[Issue], sql: str, db_path: str, error: str | None = None) -> list[str]:
    """Turn issue codes into concrete facts from the database for the next generate prompt."""
    hints: list[str] = []
    schema = table_columns(db_path)
    aliases = alias_map(sql)
    codes = {i.code for i in issues}

    def cols(table: str) -> str:
        return ", ".join(c for c, _ in schema.get(table, []))

    if "UNKNOWN_COLUMN" in codes:
        bad = re.search(r"no such column:\s*([\w.]+)", error or "")
        target = bad.group(1) if bad else ""
        if "." in target and aliases.get(target.split(".")[0]) in schema:
            table = aliases[target.split(".")[0]]
            hints.append(f"Column '{target.split('.')[1]}' does not exist in {table}. "
                         f"Columns in {table}: {cols(table)}.")
        else:
            for table in sorted(set(aliases.values()) & set(schema)):
                hints.append(f"Columns in {table}: {cols(table)}.")
        if "total" in target.lower() or "revenue" in target.lower():
            hints.append("There is no stored order total: revenue = SUM(order_items.quantity * "
                         "order_items.unit_price * (1 - order_items.discount)).")
    if "UNKNOWN_TABLE" in codes:
        hints.append(f"Available tables: {', '.join(schema)}.")
    if "AMBIGUOUS_COLUMN" in codes:
        hints.append("Qualify every column with its table alias (e.g. o.created_at, c.created_at).")
    if "EMPTY_RESULT" in codes:
        for table, column in string_filter_columns(sql, db_path):
            vals = distinct_values(db_path, table, column)
            if vals:
                hints.append(f"Actual values in {table}.{column}: {', '.join(repr(v) for v in vals)} "
                             f"(comparisons are case-sensitive).")
        if not hints:
            hints.append("Dates are ISO TEXT 'YYYY-MM-DD'; use strftime('%Y', col) or date ranges.")
    if "INTEGER_DIVISION" in codes:
        hints.append("SQLite integer division truncates: use 100.0 * a / b or CAST(a AS REAL) / b.")
    if codes & {"JOIN_FANOUT", "DUPLICATE_ROWS"}:
        hints.append("Aggregate each child table in a subquery before joining (orders 1-n order_items, "
                     "orders 1-n payments) to avoid double counting.")
    if "TIMEOUT" in codes:
        hints.append("The query was too slow: avoid cross joins and unbounded recursive CTEs.")
    return hints