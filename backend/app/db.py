"""The SQLite database (the demo shop.db), always opened read-only."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from functools import cached_property

SAMPLE_ROWS = 2  # sample rows per table shown to the model
TABLES_SQL = "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"

Tables = dict[str, list[tuple[str, str]]]  # {table: [(column, type), ...]}


@dataclass
class QueryResult:
    ok: bool
    columns: list[str] = field(default_factory=list)
    rows: list[list] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False  # more rows existed than were fetched
    error: str | None = None

    @classmethod
    def failed(cls, error: str) -> QueryResult:
        return cls(ok=False, error=error)


class Database:
    def __init__(self, path: str):
        self.path = path

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)

    def run(self, sql: str, timeout_s: float = 2.0, max_rows: int = 200) -> QueryResult:
        """Run one query with a time limit and a row cap. SQL errors come back as a failed result."""
        deadline = time.monotonic() + timeout_s
        with closing(self._connect()) as conn:
            conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)  # aborts the query when late
            try:
                cursor = conn.execute(sql)
                columns = [d[0] for d in (cursor.description or [])]
                fetched = cursor.fetchmany(max_rows + 1)
            except sqlite3.Error as e:
                if "interrupted" in str(e).lower():
                    return QueryResult.failed(f"Query timed out after {timeout_s}s (interrupted).")
                return QueryResult.failed(str(e))
        rows = [[_to_json(v) for v in row] for row in fetched[:max_rows]]
        return QueryResult(ok=True, columns=columns, rows=rows, row_count=len(rows),
                           truncated=len(fetched) > max_rows)

    def ping(self) -> bool:
        try:
            with closing(self._connect()) as conn:
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
            return True
        except sqlite3.Error:
            return False

    @cached_property
    def tables(self) -> Tables:
        with closing(self._connect()) as conn:
            names = [name for name, _ in conn.execute(TABLES_SQL).fetchall()]
            return {t: [(c[1], c[2]) for c in conn.execute(f"PRAGMA table_info({_quote(t)})")] for t in names}

    @cached_property
    def schema_text(self) -> str:
        """The stored CREATE TABLE statements (comments included) plus sample rows, for prompts."""
        parts = []
        with closing(self._connect()) as conn:
            for name, ddl in conn.execute(TABLES_SQL).fetchall():
                parts.append(ddl.strip() + ";")
                rows = conn.execute(f"SELECT * FROM {_quote(name)} LIMIT {SAMPLE_ROWS}").fetchall()
                if rows:
                    parts.append(f"-- sample rows from {name}: " + "; ".join(str(tuple(r)) for r in rows))
        return "\n".join(parts)

    def distinct_values(self, table: str, column: str, limit: int = 25) -> list | None:
        """Values of a TEXT column, or None if the column is unknown or has too many values."""
        types = dict(self.tables.get(table, []))
        if column not in types or "TEXT" not in (types[column] or "").upper():
            return None
        col = _quote(column)  # safe: the column was just checked against the schema
        res = self.run(f"SELECT DISTINCT {col} FROM {_quote(table)} WHERE {col} IS NOT NULL LIMIT {limit + 1}",
                       max_rows=limit + 1)
        values = [row[0] for row in res.rows]
        return values if res.ok and len(values) <= limit else None


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _to_json(value):
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, float):
        return round(value, 6)
    return value
