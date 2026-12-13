"""Classify a backend SQL error message into agent-fixable details (Phase 12A).

Text only: never imports a backend module. Table and column names come from the Backend
protocol (`tables()` and `explain("SELECT * FROM t")`), looked up only when an error occurs.
Contract: docs/DECISIONS.md "Phase 12 contracts", 12A.
"""

from __future__ import annotations

import difflib
import re
import threading
from typing import Any

from ukaidb.backend.base import Backend

MAX_SUGGESTIONS = 5
_WRAPPER = "EXPLAIN (FORMAT JSON) "

_COL_NOT_FOUND = re.compile(r'Referenced column "([^"]+)" not found')
_COL_NOT_IN_TABLE = re.compile(r'does not have a column named "([^"]+)"')
_TABLE_MISSING = re.compile(r'Table with name "?([^"\s]+)"? does not exist')
_AMBIGUOUS = re.compile(r'Ambiguous reference to column name "([^"]+)"')
_QUOTED = re.compile(r"'([^']+)'")
_SYNTAX_POS = re.compile(r"""syntax error at or near ("[^"]*"|'[^']*')""", re.IGNORECASE)
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TYPE_MARKERS = (
    "Conversion Error",
    "Cannot compare values of type",
    "No function matches",
    "Mismatch Type Error",
    "Unimplemented type for cast",
)


def clean_message(message: str) -> str:
    """Remove the engine's internal EXPLAIN wrapper from DuckDB's `LINE 1: ...` context."""
    if _WRAPPER not in message:
        return message
    out: list[str] = []
    shift = 0
    for line in message.split("\n"):
        i = line.find(_WRAPPER)
        if line.startswith("LINE ") and i >= 0:
            out.append(line[:i] + line[i + len(_WRAPPER) :])
            shift = len(_WRAPPER)
            continue
        if shift and line.strip() and set(line.strip()) <= {"^"}:
            lead = len(line) - len(line.lstrip())
            if lead > shift:
                out.append(line[shift:])
            # else: the caret pointed into the wrapper itself, so drop it
            shift = 0
            continue
        out.append(line)
    return "\n".join(out)


class _Schema:
    """table -> columns via the Backend protocol, cached per (pool, table, snapshot id)."""

    def __init__(self, backend: Backend) -> None:
        self._b = backend
        self._mu = threading.Lock()
        self._cache: dict[tuple[str | None, str], tuple[str | None, list[str]]] = {}

    def tables(self) -> list[str]:
        try:
            return list(self._b.tables())
        except Exception:
            return []

    def columns(self, table: str, pool_id: str | None) -> list[str]:
        try:
            snap: str | None = self._b.snapshot_id(table, pool_id)
        except Exception:
            snap = None
        key = (pool_id, table)
        with self._mu:
            hit = self._cache.get(key)
        if hit is not None and snap is not None and hit[0] == snap:
            return hit[1]
        try:
            plan = self._b.explain(f'SELECT * FROM "{table}"', pool_id)
        except Exception:
            return []
        cols = list(plan.output_columns)
        with self._mu:
            self._cache[key] = (snap, cols)
        return cols


_SCHEMAS: dict[int, tuple[Backend, _Schema]] = {}
_SCHEMAS_MU = threading.Lock()


def _schema_for(backend: Backend) -> _Schema:
    with _SCHEMAS_MU:
        hit = _SCHEMAS.get(id(backend))
        if hit is not None and hit[0] is backend:
            return hit[1]
        sch = _Schema(backend)
        _SCHEMAS[id(backend)] = (backend, sch)
        return sch


def _close(name: str, candidates: list[str]) -> list[str]:
    """Candidates ranked by similarity to name (closest first); substring matches count."""
    low = name.lower()
    scored: list[tuple[float, str]] = []
    for cand in dict.fromkeys(candidates):
        cl = cand.lower()
        r = difflib.SequenceMatcher(None, low, cl).ratio()
        if low and (low in cl or cl in low):
            r = max(r, 0.6)
        if r >= 0.5:
            scored.append((r, cand))
    scored.sort(key=lambda t: (-t[0], t[1]))
    return [c for _, c in scored]


def _tables_in_sql(sql: str, tables: list[str]) -> list[str]:
    words = {w.lower() for w in _WORD.findall(sql)}
    return [t for t in tables if t.lower() in words]


def _stray_quote(sql: str) -> bool:
    """A trailing " with an odd number of double quotes: the most common agent SQL error seen in
    the Phase 10/11 transcripts (27 of 39 run_query errors)."""
    t = sql.rstrip().rstrip(";").rstrip()
    return t.endswith('"') and t.count('"') % 2 == 1


def classify(
    message: str,
    sql: str,
    backend: Backend,
    pool_id: str | None = None,
    deprecated: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any], str | None]:
    """-> (clean message, details {kind, name, suggestions, columns}, specific hint or None)."""
    msg = clean_message(message)
    kind: str = "other"
    name: str | None = None
    alts: list[str] = []
    if m := _AMBIGUOUS.search(msg):
        kind, name = "ambiguous_column", m.group(1)
        alts = _QUOTED.findall(msg.split("\n", 1)[0])
    elif m := (_COL_NOT_FOUND.search(msg) or _COL_NOT_IN_TABLE.search(msg)):
        kind, name = "unknown_column", m.group(1)
    elif m := _TABLE_MISSING.search(msg):
        kind, name = "unknown_table", m.group(1)
    elif (
        "syntax error" in msg.lower()
        or msg.startswith("Parser Error")
        or "unterminated quoted" in msg.lower()
    ):
        kind = "syntax"
    elif any(t in msg for t in _TYPE_MARKERS):
        kind = "type_error"

    sch = _schema_for(backend)
    tables = sch.tables()
    mentioned = _tables_in_sql(sql, tables)
    columns = {t: sch.columns(t, pool_id) for t in mentioned}
    suggestions: list[str] = []
    if kind == "unknown_table" and name:
        suggestions = _close(name, tables)
    elif kind == "unknown_column" and name:
        owners: dict[str, list[str]] = {}
        for t in tables:
            for col in columns[t] if t in columns else sch.columns(t, pool_id):
                owners.setdefault(col, []).append(t)
        bare = name.rsplit(".", 1)[-1]
        suggestions = [f"{t}.{col}" for col in _close(bare, list(owners)) for t in owners[col]]
    suggestions = suggestions[:MAX_SUGGESTIONS]

    hint: str | None = None
    if kind == "unknown_column":
        if suggestions:
            dep = deprecated or {}  # never steer an agent to a deprecated column unlabelled
            shown = [
                f"{x} (deprecated; use {dep[x.lower()]})" if x.lower() in dep else x
                for x in suggestions
            ]
            hint = f'Column "{name}" does not exist. Closest existing columns: {", ".join(shown)}.'
        else:
            hint = f'Column "{name}" does not exist; check the columns of the tables you query.'
    elif kind == "unknown_table":
        if suggestions:
            hint = f'Table "{name}" does not exist. Closest tables: {", ".join(suggestions)}.'
        else:
            hint = f'Table "{name}" does not exist. Available tables: {", ".join(tables)}.'
    elif kind == "ambiguous_column":
        if alts:
            hint = f'Column "{name}" is ambiguous; qualify it as {" or ".join(alts)}.'
        else:
            hint = f'Column "{name}" is ambiguous; qualify it with its table alias.'
    elif kind == "syntax" and "unterminated quoted identifier" in msg and _stray_quote(sql):
        hint = (
            'The SQL ends with a stray double quote ("), probably left over from quoting; '
            'remove the trailing " and resend.'
        )
    elif kind == "syntax":
        pos = _SYNTAX_POS.search(msg)
        hint = (
            f"Syntax error at or near {pos.group(1)}: fix the SQL there."
            if pos
            else "Fix the SQL syntax."
        )
    elif kind == "type_error":
        hint = "Type mismatch: CAST a value to the expected type or compare like types."
    details = {"kind": kind, "name": name, "suggestions": suggestions, "columns": columns}
    return msg, details, hint
