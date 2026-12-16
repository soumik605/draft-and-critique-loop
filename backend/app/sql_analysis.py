"""Reading SQL with sqlglot: cleanup, the safety guard, and facts the critic needs. No database access."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from .db import Tables

DIALECT = "sqlite"

# Statements that change data or the schema.
FORBIDDEN_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Drop, exp.Create, exp.Alter, exp.Command, exp.Pragma)


def parse(sql: str) -> exp.Expression | None:
    try:
        return sqlglot.parse_one(sql, read=DIALECT)
    except sqlglot.errors.ParseError:
        return None


def clean_sql(sql: str) -> str:
    """Strip markdown fences and trailing semicolons that models like to add."""
    sql = sql.strip()
    fenced = re.search(r"```(?:sql)?\s*(.*?)```", sql, re.S | re.I)
    if fenced:
        sql = fenced.group(1)
    return sql.strip().rstrip(";").strip()


def guard(sql: str) -> tuple[str, str] | None:
    """(issue_code, message) if the SQL is not a single read-only query, else None."""
    if not sql.strip():
        return "SYNTAX_ERROR", "The draft is empty."
    try:
        statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
    except sqlglot.errors.ParseError as e:
        return "SYNTAX_ERROR", f"Could not parse SQL: {str(e).splitlines()[0]}"
    if len(statements) != 1:
        return "MULTIPLE_STATEMENTS", "Exactly one SQL statement is allowed."
    root = statements[0]
    if not isinstance(root, exp.Query) or root.find(*FORBIDDEN_NODES):
        return "UNSAFE_STATEMENT", "Only read-only SELECT queries are allowed."
    return None


def table_aliases(sql: str) -> dict[str, str]:
    """{alias_or_name: real_table} for every table the query references."""
    tree = parse(sql)
    if tree is None:
        return {}
    aliases = {}
    for table in tree.find_all(exp.Table):
        aliases[table.alias_or_name] = table.name
        aliases[table.name] = table.name
    return aliases


def string_filter_columns(sql: str, tables: Tables) -> list[tuple[str, str]]:
    """(table, column) pairs compared to a string literal (=, IN, LIKE). Used to explain empty results."""
    tree = parse(sql)
    if tree is None:
        return []
    aliases = table_aliases(sql)
    referenced = set(aliases.values())
    found: list[tuple[str, str]] = []
    for node in tree.find_all(exp.EQ, exp.NEQ, exp.In, exp.Like, exp.ILike):
        if not any(lit.is_string for lit in node.find_all(exp.Literal)):
            continue
        for col in node.find_all(exp.Column):
            if col.table:
                table = aliases.get(col.table)
            else:  # unqualified: the referenced table that has this column
                table = next((t for t in referenced if col.name in dict(tables.get(t, []))), None)
            if table and (table, col.name) not in found:
                found.append((table, col.name))
    return found


def has_integer_division(sql: str) -> bool:
    """COUNT(...) / COUNT(...) with no 1.0 or CAST: SQLite truncates it to an integer."""
    tree = parse(sql)
    if tree is None:
        return False
    return any((div.this.find(exp.Count) or div.expression.find(exp.Count)) and not _forces_float(div)
               for div in tree.find_all(exp.Div))


def _forces_float(node: exp.Expression) -> bool:
    if any(not lit.is_string and "." in lit.this for lit in node.find_all(exp.Literal)):
        return True
    float_types = (exp.DataType.Type.FLOAT, exp.DataType.Type.DOUBLE, exp.DataType.Type.DECIMAL)
    return any(cast.to.this in float_types for cast in node.find_all(exp.Cast))
