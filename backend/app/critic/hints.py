"""Hints: turn issue codes into concrete facts from the database for the next draft."""
from __future__ import annotations

import re

from ..db import Database, Tables
from ..sql_analysis import string_filter_columns, table_aliases
from .issues import Issue

# Facts about the demo shop data (only used when its order_items table exists).
REVENUE_HINT = ("There is no stored order total: revenue = SUM(order_items.quantity * "
                "order_items.unit_price * (1 - order_items.discount)).")
DEMO_FANOUT_EXAMPLE = " (orders 1-n order_items, orders 1-n payments)"
DATE_HINT = "Dates are ISO TEXT 'YYYY-MM-DD'; use strftime('%Y', col) or date ranges."


def enrich_hints(issues: list[Issue], sql: str, db: Database, error: str | None = None) -> list[str]:
    codes = {i.code for i in issues}
    tables = db.tables
    hints: list[str] = []
    if "UNKNOWN_COLUMN" in codes:
        hints += _unknown_column(error, table_aliases(sql), tables)
    if "UNKNOWN_TABLE" in codes:
        hints.append(f"Available tables: {', '.join(tables)}.")
    if "AMBIGUOUS_COLUMN" in codes:
        hints.append("Qualify every column with its table alias (e.g. o.created_at, c.created_at).")
    if "EMPTY_RESULT" in codes:
        value_hints = _actual_values(sql, db)
        hints += value_hints or ([] if hints else [DATE_HINT])  # no value to correct: maybe the dates
    if "INTEGER_DIVISION" in codes:
        hints.append("SQLite integer division truncates: use 100.0 * a / b or CAST(a AS REAL) / b.")
    if codes & {"JOIN_FANOUT", "DUPLICATE_ROWS"}:
        example = DEMO_FANOUT_EXAMPLE if "order_items" in tables else ""
        hints.append(f"Aggregate each child table in a subquery before joining{example} to avoid double counting.")
    if "TIMEOUT" in codes:
        hints.append("The query was too slow: avoid cross joins and unbounded recursive CTEs.")
    return hints


def _columns(tables: Tables, table: str) -> str:
    return ", ".join(column for column, _ in tables.get(table, []))


def _unknown_column(error: str | None, aliases: dict[str, str], tables: Tables) -> list[str]:
    """List the real columns: of the table the bad column was qualified with, else of every table used."""
    match = re.search(r"no such column:\s*([\w.]+)", error or "")
    name = match.group(1) if match else ""
    alias, _, column = name.partition(".")
    if column and aliases.get(alias) in tables:
        table = aliases[alias]
        hints = [f"Column '{column}' does not exist in {table}. Columns in {table}: {_columns(tables, table)}."]
    else:
        hints = [f"Columns in {t}: {_columns(tables, t)}." for t in sorted(set(aliases.values()) & set(tables))]
    if ("total" in name.lower() or "revenue" in name.lower()) and "order_items" in tables:
        hints.append(REVENUE_HINT)
    return hints


def _actual_values(sql: str, db: Database) -> list[str]:
    """For each text column the query filters on, the values that really exist."""
    hints = []
    for table, column in string_filter_columns(sql, db.tables):
        values = db.distinct_values(table, column)
        if values:
            hints.append(f"Actual values in {table}.{column}: {', '.join(repr(v) for v in values)} "
                         f"(comparisons are case-sensitive).")
    return hints
