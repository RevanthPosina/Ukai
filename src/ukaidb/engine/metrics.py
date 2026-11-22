"""A small metrics (semantic) layer: named metrics and dimensions compiled to one canonical SQL.

The definitions are trusted (ours); callers only pick names. The SQL for a request depends only
on (table, sorted by-dimensions, canonically sorted filters). It always selects every metric of
the table, so requests at the same grain with different metrics produce byte-identical SQL and
the exact cache serves the second. Projection, ordering and the limit happen afterwards in
pyarrow. The compiled SQL still goes through `engine.run()`, so safety, budgets, cache and the
one-log-row rule apply unchanged. No duckdb import: schema comes from the Backend protocol.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import Session
from ukaidb.engine.types import QueryResult

OPS = ("=", "<>", "<", "<=", ">", ">=", "in", "between", "is_null", "not_null")
_SCALAR_OPS = ("=", "<>", "<", "<=", ">", ">=")


def _bad(message: str, valid: Sequence[str] | None = None, hint: str | None = None) -> UkaiError:
    if hint is None:
        hint = ("Valid names: " + ", ".join(valid)) if valid else "Check the metric definitions."
    return UkaiError("bad_metric_request", message, hint=hint)


def _quote(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _scalar(v: Any) -> str:
    """Render one JSON scalar as a SQL literal. Never pastes text in as SQL."""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, int):
        return repr(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise _bad("filter value must be a finite number", hint="Use a finite number.")
        return repr(v)
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    raise _bad(
        f"filter value of type {type(v).__name__} is not allowed",
        hint="A value is a number, string or boolean (a list for in/between).",
    )


@dataclass(frozen=True)
class Compiled:
    sql: str
    by: tuple[str, ...]  # as requested
    metrics: tuple[str, ...]  # as requested


@dataclass
class MetricResult:
    table: pa.Table  # projected to by + metrics (request order), sorted, limited
    sql: str
    result: QueryResult


def engine_columns(engine: AgentEngine) -> dict[str, list[str]]:
    """Column names per base table, read through the Backend protocol (not the query log)."""
    be = engine.backend
    sid = f"metrics-schema-{uuid.uuid4().hex[:8]}"
    be.open_session(sid, None)
    try:
        out = {}
        for name in sorted(be.tables()):
            head = be.execute(sid, f"SELECT * FROM {_quote(name)} LIMIT 0").table
            out[name] = list(head.schema.names)
        return out
    finally:
        be.close_session(sid)


class MetricDefs:
    def __init__(self, spec: dict[str, Any], columns: dict[str, list[str]] | None = None) -> None:
        self.spec = spec
        self.columns = columns or {}
        for table, d in spec.items():
            for kind in ("metrics", "dimensions"):
                for name, item in d.get(kind, {}).items():
                    if not isinstance(item, dict) or not item.get("sql"):
                        raise ValueError(f"{table}.{kind}.{name}: needs a non-empty 'sql'")
            both = set(d.get("metrics", {})) & set(d.get("dimensions", {}))
            if both:
                raise ValueError(f"{table}: names used as both metric and dimension: {both}")

    @classmethod
    def load(cls, path: str | Path, engine: AgentEngine | None = None) -> MetricDefs:
        """Read definitions from JSON. With an engine, columns come from its schema and tables
        the engine does not have are dropped (so an agent is never offered a missing table)."""
        spec = json.loads(Path(path).read_text())
        if engine is None:
            return cls(spec)
        cols = engine_columns(engine)
        return cls({t: d for t, d in spec.items() if t in cols}, cols)

    # ---- accessors (definition order) ----

    def tables(self) -> list[str]:
        return list(self.spec)

    def _table(self, table: Any) -> dict[str, Any]:
        if not isinstance(table, str) or table not in self.spec:
            raise _bad(f"unknown table {table!r}", self.tables())
        return self.spec[table]

    def metric_names(self, table: str) -> list[str]:
        return list(self._table(table).get("metrics", {}))

    def dimension_names(self, table: str) -> list[str]:
        return list(self._table(table).get("dimensions", {}))

    def describe(self) -> str:
        """One block per table listing metric and dimension names with descriptions."""
        lines = []
        for t in self.tables():
            lines.append(f"Table {t}:")
            lines.append("  metrics:")
            for n, m in self.spec[t].get("metrics", {}).items():
                lines.append(f"    {n}: {m.get('description', '')}")
            lines.append("  dimensions (use in by and filters):")
            for n, m in self.spec[t].get("dimensions", {}).items():
                lines.append(f"    {n}: {m.get('description', '')}")
        return "\n".join(lines)

    # ---- compile ----

    def _names(self, kind: str, table: str, requested: Any, what: str, noun: str) -> list[str]:
        valid = list(self._table(table).get(kind, {}))
        if requested is None:
            requested = []
        if isinstance(requested, str) or not isinstance(requested, Sequence):
            raise _bad(f"{what} must be a list of names", valid)
        out = []
        for n in requested:
            if not isinstance(n, str) or n not in valid:
                raise _bad(f"unknown {noun} {n!r}", valid)
            if n in out:
                raise _bad(f"duplicate {noun} {n!r}", valid)
            out.append(n)
        return out

    def _filter(self, table: str, f: Any) -> tuple[str, str, str, str]:
        """-> (field, op, rendered value, rendered predicate)."""
        d = self._table(table)
        dims = d.get("dimensions", {})
        cols = self.columns.get(table, [])
        valid = [*dims, *[c for c in cols if c not in dims]]
        if not isinstance(f, Mapping):
            raise _bad("a filter is an object {field, op, value}", valid, hint=None)
        field, op, value = f.get("field"), f.get("op"), f.get("value")
        if not isinstance(field, str) or (field not in dims and field not in cols):
            raise _bad(f"unknown filter field {field!r}", valid)
        if not isinstance(op, str) or op not in OPS:
            raise _bad(f"unknown filter op {op!r}", OPS)
        lhs = f"({dims[field]['sql']})" if field in dims else _quote(field)
        if op in ("is_null", "not_null"):
            if value is not None:
                raise _bad(f"op {op} takes no value", hint="Omit value or use null.")
            return field, op, "", f"{lhs} IS {'NOT ' if op == 'not_null' else ''}NULL"
        if value is None:
            raise _bad(
                f"op {op} needs a value", hint="null is only allowed with is_null / not_null."
            )
        if op in _SCALAR_OPS:
            rendered = _scalar(value)
            return field, op, rendered, f"{lhs} {op} {rendered}"
        if not isinstance(value, list) or any(
            x is None or isinstance(x, list | dict) for x in value
        ):
            raise _bad(f"op {op} needs a list of scalar values", hint="Pass a JSON list.")
        if op == "between":
            if len(value) != 2:
                raise _bad("between needs exactly [low, high]", hint="Pass [low, high].")
            lo, hi = _scalar(value[0]), _scalar(value[1])
            return field, op, f"{lo} AND {hi}", f"{lhs} BETWEEN {lo} AND {hi}"
        items = sorted({_scalar(x) for x in value})
        if not items:
            raise _bad("in needs a non-empty list", hint="Pass at least one value.")
        rendered = ", ".join(items)
        return field, op, rendered, f"{lhs} IN ({rendered})"

    def compile(
        self,
        table: str,
        metrics: Sequence[str],
        by: Sequence[str] | None = (),
        filters: Sequence[Mapping[str, Any]] | None = (),
    ) -> Compiled:
        d = self._table(table)
        mets = self._names("metrics", table, metrics, "metrics", "metric")
        if not mets:
            raise _bad("metrics must name at least one metric", list(d.get("metrics", {})))
        by_req = self._names("dimensions", table, by, "by", "dimension")
        if filters is None:
            filters = []
        if isinstance(filters, str) or not isinstance(filters, Sequence):
            raise _bad("filters must be a list of {field, op, value}", hint=None)
        preds = sorted({self._filter(table, f) for f in filters})
        dims = d.get("dimensions", {})
        sel = [f"{dims[n]['sql']} AS {_quote(n)}" for n in sorted(by_req)]
        sel += [f"{m['sql']} AS {_quote(n)}" for n, m in d.get("metrics", {}).items()]
        sql = f"SELECT {', '.join(sel)} FROM {_quote(table)}"
        if preds:
            sql += " WHERE " + " AND ".join(p[3] for p in preds)
        if by_req:
            sql += " GROUP BY " + ", ".join(dims[n]["sql"] for n in sorted(by_req))
        return Compiled(sql, tuple(by_req), tuple(mets))


def metric_query(
    engine: AgentEngine,
    session: Session,
    defs: MetricDefs,
    table: str,
    metrics: Sequence[str],
    by: Sequence[str] | None = None,
    filters: Sequence[Mapping[str, Any]] | None = None,
    order_by: str | None = None,
    desc: bool = True,
    limit: int | None = None,
    *,
    task_id: str | None = None,
) -> MetricResult:
    compiled = defs.compile(table, metrics, by or (), filters or ())
    wanted = [*compiled.by, *compiled.metrics]
    if order_by is None:
        order_by = compiled.metrics[0]
    if order_by not in wanted:
        raise _bad(f"order_by {order_by!r} is not a requested metric or dimension", wanted)
    if not isinstance(desc, bool):
        raise _bad("desc must be true or false", hint="Pass a boolean.")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise _bad("limit must be a non-negative integer", hint="Pass an integer >= 0 or omit.")
    res = engine.run(session, compiled.sql, task_id=task_id)
    t = res.table.select(wanted)
    keys = [(order_by, "descending" if desc else "ascending")]
    keys += [(c, "ascending") for c in compiled.by if c != order_by]
    t = t.sort_by(keys)
    if limit is not None:
        t = t.slice(0, limit)
    return MetricResult(t, compiled.sql, res)
