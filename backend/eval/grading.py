"""Is a query's result the right answer? Compares values, not SQL text.

A result is correct when some of its columns hold exactly the expected rows: extra columns
(an id next to the name) are fine, row order is ignored, and numbers match to 2 decimals.
"""
from __future__ import annotations

import math
from itertools import permutations


def _norm(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), 2)
    return value


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=1e-4, abs_tol=0.01)
    return a == b


def _same_rows(expected: list[tuple], got: list[tuple]) -> bool:
    if len(expected) != len(got):
        return False
    key = repr  # values in one column share a type, so sorting by repr lines the rows up
    pairs = zip(sorted(expected, key=key), sorted(got, key=key))
    return all(len(e) == len(g) and all(_same(x, y) for x, y in zip(e, g)) for e, g in pairs)


def matches(expected_rows: list, got_rows: list) -> bool:
    expected = [tuple(_norm(v) for v in row) for row in expected_rows]
    got = [tuple(_norm(v) for v in row) for row in got_rows]
    if not expected:
        return not got
    width = len(expected[0])
    if not got or len(got[0]) < width:
        return False
    for columns in permutations(range(len(got[0])), width):  # tiny: results have a handful of columns
        if _same_rows(expected, [tuple(row[c] for c in columns) for row in got]):
            return True
    return False
