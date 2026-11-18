"""Validation of the SQL fragments agents pass to pool_delete / pool_update.

A predicate or SET expression is never trusted as text: it is first wrapped in a SELECT of the
exact shape the backend will use, which must pass the read-only safety checker and parse to
one plain SELECT node (single table, no set operation, no subquery, one select item per
expression). Only then is the fragment handed to the backend, which composes it into its own
DML. Comments are rejected outright (they could swallow the closing parenthesis); stacked
statements fail to parse inside the wrapper.
"""

from __future__ import annotations

import re
from typing import Any

from ukaidb.engine.errors import UkaiError
from ukaidb.engine.fingerprint import _walk, parse_result
from ukaidb.engine.safety import check_safe

_IDENT = re.compile(r'^(?:[A-Za-z_][A-Za-z0-9_]*|"(?:[^"]|"")+")$')


def _bad(msg: str, hint: str | None = None) -> UkaiError:
    return UkaiError("forbidden_statement", msg, hint=hint or "Use a plain SQL expression.")


def _select_node(sql: str, pool_id: str | None) -> dict[str, Any]:
    check_safe(sql, pool_id)  # forbidden_statement / sql_error for anything but one safe SELECT
    node = parse_result(sql)["statements"][0]["node"]
    if node.get("type") != "SELECT_NODE" or node.get("modifiers"):
        raise _bad("only a plain expression is allowed here")
    for n in _walk(node):
        if n.get("class") == "SUBQUERY" or n.get("type") == "SUBQUERY":
            raise _bad("subqueries are not allowed here", "Use column comparisons and literals.")
    frm = node.get("from_table") or {}
    if frm.get("type") != "BASE_TABLE" or node.get("group_expressions") or node.get("having"):
        raise _bad("only a plain expression is allowed here")
    return node


def _no_comments(text: str) -> None:
    if "--" in text or "/*" in text:
        raise _bad("comments are not allowed here")


def _quote(table: str) -> str:
    return '"' + table.replace('"', '""') + '"'


def validate_where(table: str, where: str, pool_id: str | None) -> str:
    """Return the predicate if it is a safe plain expression over `table`."""
    where = where.strip()
    if not where:
        raise _bad("empty predicate", 'Pass a predicate such as "fare < 0" (or "true").')
    _no_comments(where)
    node = _select_node(f"SELECT 1 FROM {_quote(table)} WHERE ({where})", pool_id)
    if len(node.get("select_list") or []) != 1 or node.get("where_clause") is None:
        raise _bad("malformed predicate")
    return where


def _split_top(text: str, sep: str) -> list[str]:
    """Split on `sep` outside quotes and parentheses."""
    parts, depth, quote, cur = [], 0, "", []
    for ch in text:
        if quote:
            cur.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
    if quote or depth != 0:
        raise _bad("unbalanced quotes or parentheses")
    parts.append("".join(cur))
    return parts


def _split_assignment(part: str) -> tuple[str, str]:
    depth, quote = 0, ""
    for i, ch in enumerate(part):
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "=" and depth == 0:
            before = part[i - 1] if i else ""
            after = part[i + 1] if i + 1 < len(part) else ""
            if before in "<>!=" or after == "=":
                continue
            return part[:i].strip(), part[i + 1 :].strip()
    raise _bad(f"not an assignment: {part.strip()!r}", 'Write assignments like "fare = fare * 2".')


def parse_assignments(table: str, set_sql: str, pool_id: str | None) -> list[tuple[str, str]]:
    """Parse "col = expr, col2 = expr2" into [(col, expr)], validating every expression."""
    set_sql = set_sql.strip()
    if not set_sql:
        raise _bad("empty SET clause", 'Pass assignments like "fare = fare * 2".')
    _no_comments(set_sql)
    pairs = [_split_assignment(p) for p in _split_top(set_sql, ",")]
    # cross-check my split against the parser: n comparisons, each with a plain column on the left
    node = _select_node(f"SELECT {set_sql} FROM {_quote(table)}", pool_id)
    items = node.get("select_list") or []
    if len(items) != len(pairs):
        raise _bad("could not parse the SET clause")
    out: list[tuple[str, str]] = []
    for (col, expr), item in zip(pairs, items, strict=True):
        left = item.get("left") or {}
        if item.get("type") != "COMPARE_EQUAL" or left.get("type") != "COLUMN_REF":
            raise _bad("each SET item must look like column = expression")
        names = left.get("column_names") or []
        if len(names) != 1 or not _IDENT.match(col):
            raise _bad("SET targets must be plain column names")
        ident = col[1:-1].replace('""', '"') if col.startswith('"') else col
        if ident.lower() != str(names[0]).lower():
            raise _bad("could not parse the SET clause")
        sub = _select_node(f"SELECT ({expr}) FROM {_quote(table)}", pool_id)
        if len(sub.get("select_list") or []) != 1:
            raise _bad(f"malformed expression for column {ident}")
        out.append((ident, expr))
    return out
