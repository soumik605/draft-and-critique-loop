"""SQL safety guard, read-only execution, and schema helpers. No LLM, no LangGraph."""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from functools import lru_cache

import sqlglot
from sqlglot import exp

FORBIDDEN_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Pragma)


# ---------------------------------------------------------------- cleaning + guard

def clean_sql(sql: str) -> str:
    """Strip markdown fences and trailing semicolons that models like to add."""
    sql = sql.strip()
    m = re.search(r"```(?:sql)?\s*(.*?)```", sql, re.S | re.I)
    if m:
        sql = m.group(1)
    return sql.strip().rstrip(";").strip()


def guard(sql: str) -> tuple[str, str] | None:
    """Return (issue_code, message) if the SQL is not a single read-only query, else None."""
    if not sql.strip():
        return "SYNTAX_ERROR", "The draft is empty."
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError as e:
        return "SYNTAX_ERROR", f"Could not parse SQL: {str(e).splitlines()[0]}"
    if len(statements) != 1:
        return "MULTIPLE_STATEMENTS", "Exactly one SQL statement is allowed."
    root = statements[0]
    if not isinstance(root, exp.Query) or root.find(*FORBIDDEN_NODES):
        return "UNSAFE_STATEMENT", "Only read-only SELECT queries are allowed."
    return None


# ---------------------------------------------------------------- execution

@dataclass
class ExecResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    error: str | None = None
    elapsed_ms: float = 0.0


def _json_safe(v):
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, float):
        return round(v, 6)
    return v


def run_sql(sql: str, db_path: str, timeout_s: float = 2.0, max_rows: int = 200) -> ExecResult:
    """Run one query on a READ-ONLY connection with a wall-clock timeout and a row cap."""
    start = time.monotonic()
    deadline = start + timeout_s
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    try:
        cur = conn.execute(sql)
        columns = [d[0] for d in (cur.description or [])]
        fetched = cur.fetchmany(max_rows + 1)
        rows = [[_json_safe(v) for v in r] for r in fetched[:max_rows]]
        return ExecResult(ok=True, columns=columns, rows=rows, row_count=len(rows),
                          truncated=len(fetched) > max_rows,
                          elapsed_ms=round((time.monotonic() - start) * 1000, 1))
    except sqlite3.Error as e:
        msg = str(e)
        if "interrupted" in msg.lower():
            msg = f"Query timed out after {timeout_s}s (interrupted)."
        return ExecResult(ok=False, error=msg, elapsed_ms=round((time.monotonic() - start) * 1000, 1))
    finally:
        conn.close()


def db_ok(db_path: str) -> bool:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
        conn.close()
        return True
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------- schema helpers

def _ro(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


@lru_cache(maxsize=8)
def table_columns(db_path: str) -> dict[str, list[tuple[str, str]]]:
    """{table: [(column, type), ...]} for every user table."""
    conn = _ro(db_path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {t: [(c[1], c[2]) for c in conn.execute(f'PRAGMA table_info("{t}")')] for t in tables}
    finally:
        conn.close()


@lru_cache(maxsize=8)
def schema_text(db_path: str, sample_rows: int = 2) -> str:
    """DDL (with the comments from seed_db) plus a couple of sample rows per table, for prompts."""
    conn = _ro(db_path)
    try:
        parts = []
        for name, ddl in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            parts.append(ddl.strip() + ";")
            rows = conn.execute(f'SELECT * FROM "{name}" LIMIT {int(sample_rows)}').fetchall()
            if rows:
                parts.append(f"-- sample rows from {name}: " + "; ".join(str(tuple(r)) for r in rows))
        return "\n".join(parts)
    finally:
        conn.close()


def distinct_values(db_path: str, table: str, column: str, limit: int = 25) -> list | None:
    """Distinct values of a TEXT column, or None if the column is unknown / too many values."""
    cols = dict(table_columns(db_path).get(table, []))
    if column not in cols or "TEXT" not in (cols[column] or "").upper():
        return None
    conn = _ro(db_path)
    try:  # identifiers are validated against the schema above, so quoting is safe
        vals = [r[0] for r in conn.execute(
            f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL LIMIT {limit + 1}')]
        return vals if len(vals) <= limit else None
    finally:
        conn.close()


def alias_map(sql: str) -> dict[str, str]:
    """{alias_or_name: real_table} for every table referenced in the query."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return {}
    out = {}
    for t in tree.find_all(exp.Table):
        out[t.alias_or_name] = t.name
        out[t.name] = t.name
    return out


def string_filter_columns(sql: str, db_path: str) -> list[tuple[str, str]]:
    """(table, column) pairs compared to a string literal (=, IN, LIKE). Used to explain empty results."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.ParseError:
        return []
    aliases = alias_map(sql)
    schema = table_columns(db_path)
    referenced = set(aliases.values())
    found: list[tuple[str, str]] = []
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
        if not any(isinstance(lit, exp.Literal) and lit.is_string for lit in node.find_all(exp.Literal)):
            continue
        for col in node.find_all(exp.Column):
            if col.table:
                table = aliases.get(col.table)
            else:  # unqualified: pick the referenced table that has this column
                table = next((t for t in referenced if col.name in dict(schema.get(t, []))), None)
            if table and (table, col.name) not in found:
                found.append((table, col.name))
    return found