"""Semantic layer: governed metrics compiled to one canonical SQL, with receipts and audits.

The model (bench/commerce_semantic.json for the commerce bench) is trusted: lead-written and
reviewed. Requests are not. A request names metrics, dimensions and filter values; every value
is validated against the model and rendered as a SQL literal, so a request can never inject SQL.
Bad requests raise UkaiError("bad_semantic_request") before `engine.run()`, so they never reach
the engine or its log.

`compile` is pure and deterministic (filters are normalized by sorting). `query` runs the
compiled SQL through `engine.run()` with an annotation, which stores the normalized request in
the query log; `explain_answer` rebuilds a plain-language explanation from that log row alone
and checks it against the model. No duckdb import: everything goes through the engine.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pyarrow as pa

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.provenance import Provenance
from ukaidb.engine.session import Session
from ukaidb.engine.types import QueryResult

SCALAR_OPS = ("=", "<>", "<", "<=", ">", ">=")
OPS = (*SCALAR_OPS, "in", "between")
AGGS = ("sum", "avg", "count")
DIM_TYPES = ("date", "int", "string")
REQUEST_KEYS = ("metrics", "group_by", "filters", "order_by", "limit")
_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BASES = ("order", "line")  # CTE order: line_base refers to order_base


def _bad(message: str, hint: str) -> UkaiError:
    return UkaiError("bad_semantic_request", message, hint=hint)


def _names(names: Sequence[str]) -> str:
    return ", ".join(names)


# ---------- model ----------


def _need(cond: bool, message: str) -> None:
    if not cond:
        raise ValueError(f"invalid semantic model: {message}")


def _is_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


class SemanticModel:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = json.loads(json.dumps(spec))  # deep copy, JSON-only by construction
        self.name: str = self.spec["name"]
        self.version: int = self.spec["version"]
        self.description: str = self.spec["description"]
        self.bases: dict[str, dict[str, Any]] = self.spec["bases"]
        self.dimensions: dict[str, dict[str, Any]] = self.spec["dimensions"]
        self.metrics: dict[str, dict[str, Any]] = self.spec["metrics"]
        canon = json.dumps(self.spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        self.hash: str = hashlib.sha256(canon.encode()).hexdigest()[:16]

    @classmethod
    def from_dict(cls, spec: Mapping[str, Any]) -> SemanticModel:
        _validate(spec)
        return cls(dict(spec))

    @classmethod
    def load(cls, path: str | Path) -> SemanticModel:
        return cls.from_dict(json.loads(Path(path).read_text()))

    def describe(self) -> str:
        """Agent-facing text: every metric and dimension with its description and grain, and
        the grain rules."""
        out = [
            f"Semantic model {self.name} (v{self.version}, hash {self.hash}). {self.description}",
            "Use query_metrics with metric and dimension names; the SQL is written for you.",
            "Grains: " + "; ".join(f"{b} = {self.bases[b]['description']}" for b in _BASES),
            "Metrics:",
        ]
        for n, m in self.metrics.items():
            out.append(f"- {n} [{m['base']} grain, {m['agg']}]: {m['description']}")
        out.append("Dimensions:")
        for n, d in self.dimensions.items():
            out.append(f"- {n} [{d['base']} grain, {d['type']}]: {d['description']}")
        out += [
            "Grain rules:",
            "- All metrics in one request must share one grain.",
            "- An order-grain metric cannot be grouped by a line-grain dimension "
            "(it would count each order once per line); the request is refused.",
            "- Filtering an order-grain metric on a line-grain dimension means orders with "
            "at least one matching line; the receipt says so.",
            "Request: metrics (required), group_by, filters ({dimension, op, value}), order_by, "
            "limit. Ops: " + " ".join(OPS) + " (in takes a non-empty list; between takes "
            "[low, high], inclusive). Dates are YYYY-MM-DD. Output columns are the group_by "
            "dimensions, then the metrics; rows are ordered by group_by unless order_by is given.",
            "For questions this model does not cover, use run_query.",
        ]
        return "\n".join(out)


def _validate(spec: Mapping[str, Any]) -> None:
    _need(isinstance(spec, Mapping), "the model must be an object")
    for k in ("name", "version", "description", "bases", "dimensions", "metrics"):
        _need(k in spec, f"missing {k!r}")
    _need(_is_str(spec["name"]), "name must be a non-empty string")
    _need(
        isinstance(spec["version"], int) and not isinstance(spec["version"], bool),
        "version must be an int",
    )
    _need(isinstance(spec["description"], str), "description must be a string")
    bases = spec["bases"]
    _need(isinstance(bases, Mapping) and set(bases) == set(_BASES), f"bases must be {_BASES}")
    for b, d in bases.items():
        _need(isinstance(d, Mapping), f"base {b!r} must be an object")
        _need(_is_str(d.get("sql")), f"base {b!r}: sql must be a non-empty string")
        _need(_is_str(d.get("description")), f"base {b!r}: description must be a string")
        key = d.get("key")
        _need(
            isinstance(key, list) and bool(key) and all(_is_str(k) for k in key),
            f"base {b!r}: key must be a non-empty list of column names",
        )
    _need(len(bases["order"]["key"]) == 1, "the order base needs a single-column key")
    _need(bases["line"].get("parent") == "order", "the line base must have parent 'order'")
    dims, mets = spec["dimensions"], spec["metrics"]
    _need(isinstance(dims, Mapping) and bool(dims), "dimensions must be a non-empty object")
    _need(isinstance(mets, Mapping) and bool(mets), "metrics must be a non-empty object")
    for n, d in dims.items():
        _need(isinstance(n, str) and bool(_IDENT.match(n)), f"dimension name {n!r} is not simple")
        _need(isinstance(d, Mapping), f"dimension {n!r} must be an object")
        _need(d.get("base") in bases, f"dimension {n!r}: unknown base {d.get('base')!r}")
        _need(_is_str(d.get("expr")), f"dimension {n!r}: expr must be a non-empty string")
        _need(d.get("type") in DIM_TYPES, f"dimension {n!r}: type must be one of {DIM_TYPES}")
        _need(_is_str(d.get("description")), f"dimension {n!r}: description must be a string")
    for n, m in mets.items():
        _need(isinstance(n, str) and bool(_IDENT.match(n)), f"metric name {n!r} is not simple")
        _need(n not in dims, f"{n!r} is both a metric and a dimension")
        _need(isinstance(m, Mapping), f"metric {n!r} must be an object")
        _need(m.get("base") in bases, f"metric {n!r}: unknown base {m.get('base')!r}")
        _need(m.get("agg") in AGGS, f"metric {n!r}: agg must be one of {AGGS}")
        _need(_is_str(m.get("expr")), f"metric {n!r}: expr must be a non-empty string")
        _need(m["expr"] != "*" or m["agg"] == "count", f"metric {n!r}: '*' is only valid for count")
        _need(
            m.get("filter") is None or _is_str(m["filter"]),
            f"metric {n!r}: filter must be a non-empty string when present",
        )
        _need(_is_str(m.get("description")), f"metric {n!r}: description must be a string")


# ---------- request validation ----------


@dataclass(frozen=True)
class Compiled:
    sql: str
    grain: str  # "order" or "line"
    notes: tuple[str, ...]


def _literal(dim: str, typ: str, v: Any) -> str:
    """One filter value as a SQL literal, checked against the dimension's type."""
    if typ == "int":
        if isinstance(v, bool) or not isinstance(v, int):
            raise _bad(
                f"value {v!r} for {dim} must be an integer",
                f"{dim} is an int dimension; pass a JSON integer such as 2024, not a string.",
            )
        return str(v)
    if typ == "date":
        if not isinstance(v, str) or not _ISO_DATE.match(v):
            raise _bad(
                f"value {v!r} for {dim} must be an ISO date",
                f"{dim} is a date dimension; pass a string like '2024-11-29' (YYYY-MM-DD).",
            )
        try:
            dt.date.fromisoformat(v)
        except ValueError:
            raise _bad(
                f"value {v!r} for {dim} is not a real calendar date",
                "Pass a real date such as '2024-11-29' (YYYY-MM-DD).",
            ) from None
        return f"DATE '{v}'"
    if not isinstance(v, str):
        raise _bad(
            f"value {v!r} for {dim} must be a string",
            f"{dim} is a string dimension; pass a JSON string.",
        )
    if "\x00" in v:
        raise _bad(f"value for {dim} contains a NUL character", "Remove the NUL character.")
    return "'" + v.replace("'", "''") + "'"


def _human(v: Any) -> str:
    return "'" + v + "'" if isinstance(v, str) else str(v)


def _filter_text(f: Mapping[str, Any]) -> str:
    d, op, v = f["dimension"], f["op"], f["value"]
    if op == "between" and isinstance(v, list) and len(v) == 2:
        return f"{d} between {_human(v[0])} and {_human(v[1])} (inclusive)"
    if op == "in" and isinstance(v, list):
        return f"{d} in ({', '.join(_human(x) for x in v)})"
    return f"{d} {op} {_human(v)}"


def _normalize(model: SemanticModel, request: Any) -> dict[str, Any]:
    """Validate a request and return its normalized form (filters sorted)."""
    if not isinstance(request, Mapping):
        raise _bad("request must be an object", f"Pass an object with keys: {_names(REQUEST_KEYS)}")
    extra = sorted(str(k) for k in set(request) - set(REQUEST_KEYS))
    if extra:
        raise _bad(
            f"unknown request key(s) {extra}",
            f"Allowed keys: {_names(REQUEST_KEYS)} (metrics required)",
        )

    def str_list(key: str, valid: Sequence[str], required: bool = False) -> list[str]:
        v = request.get(key, [])
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise _bad(f"{key} must be a list of names", f"Valid names: {_names(valid)}")
        if required and not v:
            raise _bad(f"{key} must name at least one metric", f"Valid metrics: {_names(valid)}")
        if len(set(v)) != len(v):
            raise _bad(f"{key} lists a name twice", "Name each one once.")
        return list(v)

    metrics = str_list("metrics", list(model.metrics), required=True)
    for m in metrics:
        if m not in model.metrics:
            raise _bad(f"unknown metric {m!r}", f"Valid metrics: {_names(list(model.metrics))}")
    group_by = str_list("group_by", list(model.dimensions))
    for g in group_by:
        if g not in model.dimensions:
            raise _bad(
                f"unknown dimension {g!r} in group_by",
                f"Valid dimensions: {_names(list(model.dimensions))}",
            )
    filters_in = request.get("filters", [])
    if not isinstance(filters_in, list):
        raise _bad("filters must be a list", "Each filter is {dimension, op, value}.")
    filters: list[dict[str, Any]] = []
    for f in filters_in:
        if not isinstance(f, Mapping) or set(f) != {"dimension", "op", "value"}:
            raise _bad(
                f"bad filter {f!r}", "Each filter is an object with exactly dimension, op, value."
            )
        dim, op, val = f["dimension"], f["op"], f["value"]
        if not isinstance(dim, str) or dim not in model.dimensions:
            raise _bad(
                f"unknown dimension {dim!r} in filters",
                f"Valid dimensions: {_names(list(model.dimensions))}",
            )
        if not isinstance(op, str) or op not in OPS:
            raise _bad(f"unknown op {op!r}", f"Valid ops: {_names(OPS)}")
        typ = model.dimensions[dim]["type"]
        if op == "in":
            if not isinstance(val, list) or not val:
                raise _bad(f"in needs a non-empty list for {dim}", "Pass value as a list.")
            for x in val:
                _literal(dim, typ, x)
        elif op == "between":
            if not isinstance(val, list) or len(val) != 2:
                raise _bad(
                    f"between needs a list of exactly 2 values for {dim}", "Pass [low, high]."
                )
            for x in val:
                _literal(dim, typ, x)
        else:
            _literal(dim, typ, val)
        filters.append({"dimension": dim, "op": op, "value": val})
    filters.sort(key=lambda f: (f["dimension"], f["op"], json.dumps(f["value"], sort_keys=True)))
    out: dict[str, Any] = {"metrics": metrics, "group_by": group_by, "filters": filters}
    if "order_by" in request:
        order_by = str_list("order_by", [*group_by, *metrics])
        for o in order_by:
            if o not in [*group_by, *metrics]:
                raise _bad(
                    f"order_by {o!r} is not in the output",
                    f"Output columns: {_names([*group_by, *metrics])}",
                )
        out["order_by"] = order_by
    if "limit" in request:
        lim = request["limit"]
        if isinstance(lim, bool) or not isinstance(lim, int) or lim < 1:
            raise _bad("limit must be a positive integer", "Pass an integer >= 1 or omit limit.")
        out["limit"] = lim
    return out


# ---------- compile ----------


def compile(model: SemanticModel, request: Any) -> Compiled:  # noqa: A001
    """Pure and deterministic: the same (model, request) always yields the same SQL."""
    req = _normalize(model, request)
    grains = {model.metrics[m]["base"] for m in req["metrics"]}
    if len(grains) > 1:
        by_grain = {g: [m for m in req["metrics"] if model.metrics[m]["base"] == g] for g in grains}
        raise _bad(
            "metrics have different grains: "
            + "; ".join(f"{g}: {_names(ms)}" for g, ms in sorted(by_grain.items())),
            "Ask for metrics of one grain per request (one request per grain).",
        )
    grain = grains.pop()
    dims = model.dimensions
    if grain == "order":
        for g in req["group_by"]:
            if dims[g]["base"] == "line":
                raise _bad(
                    f"cannot group order-grain metrics by line-grain dimension {g!r}",
                    "Grouping by a line attribute would count each order once per line. Use a "
                    "line-grain metric, or filter on the line dimension instead of grouping.",
                )
    select = [f"{dims[g]['expr']} AS {g}" for g in req["group_by"]]
    for m in req["metrics"]:
        d = model.metrics[m]
        agg = f"{d['agg']}({d['expr']})"
        if d.get("filter"):
            agg += f" FILTER (WHERE ({d['filter']}))"
        select.append(f"{agg} AS {m}")
    where: list[str] = []
    line_where: list[str] = []
    line_texts: list[str] = []
    notes: list[str] = []
    for f in req["filters"]:
        dim, op, val = f["dimension"], f["op"], f["value"]
        typ = dims[dim]["type"]
        expr = f"({dims[dim]['expr']})"
        if op == "in":
            cond = f"{expr} IN ({', '.join(_literal(dim, typ, x) for x in val)})"
        elif op == "between":
            cond = f"{expr} BETWEEN {_literal(dim, typ, val[0])} AND {_literal(dim, typ, val[1])}"
        else:
            cond = f"{expr} {op} {_literal(dim, typ, val)}"
        if grain == "order" and dims[dim]["base"] == "line":
            line_where.append(cond)
            line_texts.append(_filter_text(f))
        else:
            where.append(cond)
    if line_where:
        key = model.bases["order"]["key"][0]
        where.append(f"{key} IN (SELECT {key} FROM line_base WHERE {' AND '.join(line_where)})")
        names = sorted(
            {f["dimension"] for f in req["filters"] if dims[f["dimension"]]["base"] == "line"}
        )
        notes.append(
            f"Filter on {_names(names)} applied as: orders with at least one line where "
            + " and ".join(line_texts)
            + ". Each qualifying order is counted once, whatever the number of matching lines."
        )
    order_names = list(req.get("order_by", []))
    order_names += [g for g in req["group_by"] if g not in order_names]
    sql = (
        f"WITH order_base AS (\n{model.bases['order']['sql']}\n),\n"
        f"line_base AS (\n{model.bases['line']['sql']}\n)\n"
        f"SELECT {', '.join(select)}\nFROM {grain}_base"
    )
    if where:
        sql += "\nWHERE " + "\n  AND ".join(where)
    if req["group_by"]:
        sql += "\nGROUP BY " + ", ".join(str(i + 1) for i in range(len(req["group_by"])))
    if order_names and (req["group_by"] or "order_by" in req):
        sql += "\nORDER BY " + ", ".join(order_names)
    if "limit" in req:
        sql += f"\nLIMIT {req['limit']}"
    return Compiled(sql, grain, tuple(notes))


# ---------- query and receipt ----------


@dataclass
class SemanticResult:
    table: pa.Table
    result: QueryResult
    sql: str
    receipt: dict[str, Any]


def _receipt(
    model: SemanticModel, req: dict[str, Any], c: Compiled, res: QueryResult
) -> dict[str, Any]:
    used = list(req["group_by"])
    for f in req["filters"]:
        if f["dimension"] not in used:
            used.append(f["dimension"])
    return {
        "query_id": res.provenance.query_id,
        "model_hash": model.hash,
        "request": req,
        "metrics": [
            {"name": m, "description": model.metrics[m]["description"]} for m in req["metrics"]
        ],
        "dimensions": [
            {"name": d, "description": model.dimensions[d]["description"]} for d in used
        ],
        "filters_text": [_filter_text(f) for f in req["filters"]],
        "notes": list(c.notes),
        "sql": c.sql,
        "snapshot_ids": dict(res.provenance.snapshot_ids),
        "outcome": res.outcome,
        "row_count": res.table.num_rows,
    }


def query(
    engine: AgentEngine,
    session: Session,
    model: SemanticModel,
    request: Any,
    task_id: str | None = None,
) -> SemanticResult:
    """Compile and run a request: exactly one log row, carrying the request as an annotation."""
    req = _normalize(model, request)
    c = compile(model, req)
    res = engine.run(
        session,
        c.sql,
        task_id=task_id,
        annotation={
            "kind": "semantic",
            "model": model.name,
            "model_hash": model.hash,
            "request": req,
        },
    )
    return SemanticResult(res.table, res, c.sql, _receipt(model, req, c, res))


# ---------- explain ----------


def _annotation(log_row: Mapping[str, Any]) -> dict[str, Any]:
    raw = log_row.get("annotation")
    ann: Any = None
    if isinstance(raw, str):
        try:
            ann = json.loads(raw)
        except ValueError:
            ann = None
    elif isinstance(raw, Mapping):
        ann = dict(raw)
    if not isinstance(ann, dict) or ann.get("kind") != "semantic":
        raise _bad(
            f"query {log_row.get('query_id')} was not a semantic query",
            "Only answers produced by query_metrics can be explained; raw SQL has no model.",
        )
    return ann


def explain_answer(
    model: SemanticModel, log_row: Mapping[str, Any], provenance: Provenance | None = None
) -> str:
    ann = _annotation(log_row)
    req = ann.get("request") or {}
    qid = log_row.get("query_id")
    logged = ann.get("model")
    now = "" if logged == model.name else f"; checked against model {model.name}"
    out = [f"Answer {qid}: governed metrics from model {logged}{now}."]
    for m in req.get("metrics", []):
        d = model.metrics.get(m)
        out.append(f"Metric {m}: " + (d["description"] if d else "(no longer in the model)"))
    if req.get("group_by"):
        out.append("Grouped by:")
        for g in req["group_by"]:
            d = model.dimensions.get(g)
            out.append(f"- {g}: " + (d["description"] if d else "(no longer in the model)"))
    filters = req.get("filters") or []
    if filters:
        out.append("Filters:")
        for f in filters:
            d = model.dimensions.get(f.get("dimension"))
            desc = f" ({d['description']})" if d else ""
            out.append(f"- {_filter_text(f)}{desc}")
    else:
        out.append("Filters: none.")
    try:
        compiled: Compiled | None = compile(model, req)
    except UkaiError:
        compiled = None
    for n in compiled.notes if compiled else ():
        out.append("Note: " + n)
    ts = log_row.get("ts")
    when = (
        dt.datetime.fromtimestamp(ts, dt.UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
        if isinstance(ts, int | float)
        else "an unknown time"
    )
    rows = log_row.get("rows_returned")
    out.append(
        f"Ran at {when}: outcome {log_row.get('outcome')}, "
        + (f"{rows} row(s) returned." if rows is not None else "no rows recorded.")
    )
    snaps = log_row.get("snapshot_ids")
    if isinstance(snaps, str):
        try:
            snaps = json.loads(snaps)
        except ValueError:
            snaps = None
    if snaps:
        out.append(
            "Data read (snapshot ids): " + ", ".join(f"{t}={s}" for t, s in sorted(snaps.items()))
        )
    if compiled is not None and compiled.sql == log_row.get("sql"):
        out.append(f"Verified: the SQL matches model {model.hash}.")
    else:
        out.append(
            f"The model has changed since this answer ran (it ran under {ann.get('model_hash')}, "
            f"the model now is {model.hash}); the recorded SQL no longer matches what the model "
            "would write for this request. Treat the descriptions above as the current wording."
        )
    if provenance is not None and qid:
        try:
            events = provenance.why_invalidated(str(qid))
        except KeyError:
            events = []
        if events:
            out.append(
                "This answer is stale: the data it read has since been changed by event(s) "
                + ", ".join(events)
                + ". Re-run the request for a current number."
            )
    return "\n".join(out)
