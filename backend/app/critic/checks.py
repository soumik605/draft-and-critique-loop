"""Free checks (no LLM): database errors as issues, and sanity checks on a query's result."""
from __future__ import annotations

import re

from ..db import QueryResult
from ..sql_analysis import has_integer_division
from .issues import Issue


def execution_issue(error: str) -> Issue:
    """Turn a SQLite error message into a blocker with the most specific code."""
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


def result_checks(question: str, sql: str, result: QueryResult) -> list[Issue]:
    """Problems visible from the SQL text and its result, before asking the LLM judge."""
    upper = sql.upper()
    int_div = has_integer_division(sql)
    issues = _empty_result(result, int_div)
    if int_div:
        issues.append(_check("INTEGER_DIVISION", "major",
                             "COUNT/COUNT division is integer division in SQLite and truncates to 0 or 1.",
                             suggested_fix="Multiply by 1.0 (or 100.0 for a percentage) before dividing."))
    if re.search(r"SELECT\s+(DISTINCT\s+)?\*", upper):
        issues.append(_check("SELECT_STAR", "minor", "SELECT * returns columns the question did not ask for."))
    issues += _suspicious_rows(result, upper)
    issues += _missing_limit(question, upper)
    return issues


def _check(code: str, severity: str, message: str, **extra) -> Issue:
    return Issue(code=code, severity=severity, message=message, source="check", **extra)


def _empty_result(result: QueryResult, int_div: bool) -> list[Issue]:
    if result.row_count == 0:
        return [_check("EMPTY_RESULT", "major",
                       "The query returned no rows. Check filter values (case, spelling) and joins.")]
    cells = [v for row in result.rows for v in row]
    # SUM/COUNT/AVG over zero matching rows gives one row of NULL/0 instead of no rows
    if result.row_count == 1 and cells and not int_div and all(v is None or v == 0 for v in cells):
        return [_check("EMPTY_RESULT", "major",
                       "The aggregate returned only NULL/0, so the filters probably matched no rows. "
                       "Check filter values (case, spelling) and date logic.")]
    return []


def _suspicious_rows(result: QueryResult, upper_sql: str) -> list[Issue]:
    """Duplicate rows (a join fanning out) and columns that are NULL everywhere."""
    if result.row_count <= 1:
        return []
    issues = []
    has_duplicates = len({tuple(row) for row in result.rows}) < len(result.rows)
    if has_duplicates and "DISTINCT" not in upper_sql and "GROUP BY" not in upper_sql:
        issues.append(_check("DUPLICATE_ROWS", "minor", "Result has duplicate rows; a join may be fanning out."))
    for i, col in enumerate(result.columns):
        if all(row[i] is None for row in result.rows):
            issues.append(_check("ALL_NULL_COLUMN", "minor",
                                 f"Column '{col}' is NULL in every row; check the join or expression.", location=col))
    return issues


def _missing_limit(question: str, upper_sql: str) -> list[Issue]:
    asked = re.search(r"\b(top|first|best|highest|lowest|most|least)\s+(\d+)\b", question, re.I)
    if not asked or "LIMIT" in upper_sql:
        return []
    return [_check("MISSING_ORDER_LIMIT", "major",
                   f"The question asks for {asked.group(0)!r} but the query has no LIMIT.",
                   suggested_fix=f"ORDER BY the ranking expression and LIMIT {asked.group(2)}.")]
