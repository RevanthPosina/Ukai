"""Offline "derivation cache" replay study (bench code, no engine changes, no LLM calls).

Replays a finished run's query log in ts order against one shared cache per seed and asks, for
every executed query Q: would an exact hit answer it? If not, could Q be *derived* from an
earlier cached result C (same FROM/WHERE/GROUP BY/HAVING, Q's columns a subset of C's, compatible
ORDER BY/LIMIT) by re-projecting C's stored Arrow table? Every derived answer is verified against
Q's real stored result.

Simplification (documented, not hidden): Q's output column names are taken from Q's stored
result. A real implementation would get them from binding Q (no execution); we do not have the
database here, so this is the stand-in. Values are what is actually verified.
"""

from __future__ import annotations

import copy
import functools
import json
import math
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from ukaidb.engine import fingerprint as fp

DATE_PART_FUNCS = frozenset({"year", "month", "day", "hour", "minute", "second", "quarter"})
REL_TOL = 1e-9
REL_TOL_REAGG = 1e-6  # re-aggregated sums/averages: summation order changes the last bits
ABS_TOL = 1e-12
BIG_LIMIT = 9223372036854775807


@functools.lru_cache(maxsize=1)
def _aggregate_names() -> frozenset[str]:
    con = duckdb.connect(":memory:")
    rows = con.execute(
        "SELECT DISTINCT lower(function_name) FROM duckdb_functions() "
        "WHERE function_type = 'aggregate'"
    ).fetchall()
    con.close()
    return frozenset(r[0] for r in rows) | {"count_star"}


# --- query analysis -----------------------------------------------------------------------


@dataclass
class Parsed:
    sql: str
    reason: str | None = None  # not None: unsupported for derivation
    select: list[str] = field(default_factory=list)  # canonical select exprs, alias stripped
    aliases: list[str] = field(default_factory=list)
    has_agg: bool = False
    distinct: bool = False
    parts: tuple[str, ...] = ()  # (from, cte, where, group, having, distinct)
    order: list[tuple[str, str, str]] = field(default_factory=list)  # (expr, dir, nulls)
    limit: int | None = None
    offset: int | None = None
    # structure used by the "filter" and "rollup" rules
    sel_nodes: list[dict[str, Any]] = field(default_factory=list)
    group: list[str] = field(default_factory=list)  # canonical GROUP BY exprs (sorted dumps)
    where_conj: dict[str, dict[str, Any]] = field(default_factory=dict)  # top-level AND conjuncts

    @property
    def ok(self) -> bool:
        return self.reason is None

    @property
    def core_key(self) -> str:
        return "\x00".join(self.parts)


def _dumps(o: Any) -> str:
    return json.dumps(o, sort_keys=True, separators=(",", ":"))


def _noalias(e: dict[str, Any]) -> dict[str, Any]:
    return {**e, "alias": ""}


def _is_int_const(e: Any) -> int | None:
    if isinstance(e, dict) and e.get("class") == "CONSTANT":
        lit = e.get("literal")
        if isinstance(lit, dict) and lit.get("kind") == "INTEGER":
            try:
                return int(lit["text"])
            except (KeyError, ValueError):
                return None
    return None


def _single_name(e: Any) -> str | None:
    if isinstance(e, dict) and e.get("class") == "COLUMN_REF":
        cn = e.get("column_names")
        if isinstance(cn, list) and len(cn) == 1 and isinstance(cn[0], str):
            return cn[0].lower()
    return None


def _normalize_synonyms(o: Any) -> None:
    """In place: hour(x) -> date_part('hour', x); date_part('HOUR', x) -> date_part('hour', x)."""
    for n in fp._walk(o):
        if n.get("class") != "FUNCTION":
            continue
        name = n.get("function_name")
        args = n.get("arguments")
        if name in DATE_PART_FUNCS and isinstance(args, list) and len(args) == 1:
            n["function_name"] = "date_part"
            n["qualified_name"] = {"path": ["date_part"]}
            n["arguments"] = [
                {
                    "name": "",
                    "expression": {
                        "class": "CONSTANT",
                        "type": "VALUE_CONSTANT",
                        "alias": "",
                        "literal": {"kind": "STRING", "text": name},
                    },
                },
                *args,
            ]
        elif name == "date_part" and isinstance(args, list) and len(args) >= 2:
            first = args[0].get("expression") if isinstance(args[0], dict) else None
            lit = first.get("literal") if isinstance(first, dict) else None
            if isinstance(lit, dict) and lit.get("kind") == "STRING":
                lit["text"] = str(lit.get("text", "")).lower()


def _limit_value(e: Any) -> int | None | str:
    """int, None (absent), or 'bad'."""
    if e is None:
        return None
    v = _is_int_const(e)
    return v if v is not None and v >= 0 else "bad"


def analyze(sql: str) -> Parsed:
    p = Parsed(sql)
    try:
        stmts = fp.parse(sql)
    except Exception:  # noqa: BLE001 - any parse failure just means "unsupported"
        p.reason = "unparseable"
        return p
    if len(stmts) != 1:
        p.reason = "multiple statements"
        return p
    pre = fp._strip_and_lower(copy.deepcopy(stmts[0]))
    pre = fp._rename_aliases(pre)
    if not fp._cacheable(pre):
        p.reason = "not cacheable"
        return p
    if any(n.get("class") == "WINDOW" for n in fp._walk(pre)):
        p.reason = "window function"
        return p
    node = pre.get("node") if isinstance(pre, dict) else None
    if not isinstance(node, dict) or node.get("type") != "SELECT_NODE":
        p.reason = "not a single SELECT (set operation)"
        return p
    if node.get("qualify") or node.get("sample"):
        p.reason = "qualify/sample"
        return p
    select_list = node.get("select_list") or []
    if not select_list or any(it.get("class") == "STAR" for it in select_list):
        p.reason = "star select"
        return p
    aliases = [str(it.get("alias") or "").lower() for it in select_list]
    bare = [_noalias(it) for it in select_list]
    amap: dict[str, Any] = {}
    for a, b in zip(aliases, bare, strict=True):
        if a and a not in amap and _single_name(b) != a:
            amap[a] = b

    def resolve(e: Any) -> Any:
        """Positional ref / select alias -> the select expression it names."""
        n = _is_int_const(e)
        if n is not None:
            if 1 <= n <= len(bare):
                return bare[n - 1]
            raise ValueError("positional ref out of range")
        nm = _single_name(e)
        if nm is not None and nm in amap:
            return amap[nm]
        return e

    def subst(o: Any) -> Any:
        """Replace alias column refs inside a WHERE/HAVING tree by the aliased expression."""
        if isinstance(o, list):
            return [subst(x) for x in o]
        if not isinstance(o, dict):
            return o
        nm = _single_name(o)
        if nm is not None and nm in amap:
            return copy.deepcopy(amap[nm])
        return {k: subst(v) for k, v in o.items()}

    mods = node.get("modifiers") or []
    order_raw: list[dict[str, Any]] = []
    for m in mods:
        t = m.get("type")
        if t == "ORDER_MODIFIER":
            order_raw = m.get("orders") or []
        elif t == "LIMIT_MODIFIER":
            if m.get("limit_type", "ROW_COUNT") != "ROW_COUNT":
                p.reason = "non row-count limit"
                return p
            lim, off = _limit_value(m.get("limit")), _limit_value(m.get("offset"))
            if lim == "bad" or off == "bad":
                p.reason = "non-constant limit"
                return p
            p.limit, p.offset = lim, off  # type: ignore[assignment]
        elif t == "DISTINCT_MODIFIER":
            if m.get("distinct_on_targets"):
                p.reason = "DISTINCT ON"
                return p
            p.distinct = True
        else:
            p.reason = f"unsupported modifier {t}"
            return p
    gexprs = node.get("group_expressions") or []
    gsets = node.get("group_sets") or []
    n_g = len(gexprs)
    if (n_g and gsets != [list(range(n_g))]) or (not n_g and gsets not in ([], [[]])):
        p.reason = "grouping sets"
        return p
    aggs = _aggregate_names()

    def item_has_agg(it: Any) -> bool:
        return any(
            n.get("class") == "FUNCTION" and n.get("function_name") in aggs for n in fp._walk(it)
        )

    item_agg = [item_has_agg(it) for it in bare]
    p.has_agg = any(item_agg)
    try:
        if node.get("aggregate_handling") == "FORCE_AGGREGATES" and not n_g:
            group = [b for b, ag in zip(bare, item_agg, strict=True) if not ag]  # GROUP BY ALL
        else:
            group = [resolve(g) for g in gexprs]
        where = subst(node.get("where_clause"))
        having = subst(node.get("having"))
        order = [(resolve(o["expression"]), o) for o in order_raw]
    except ValueError:
        p.reason = "bad positional reference"
        return p
    # rebuild a statement and finish canonicalization (alias renaming already done)
    shell = {
        "from": node.get("from_table"),
        "cte": node.get("cte_map"),
        "where": where,
        "group": group,
        "having": having,
        "select": bare,
        "order": [e for e, _ in order],
    }
    shell = fp._sort_pass(shell)
    _normalize_synonyms(shell)
    gs = sorted(_dumps(g) for g in shell["group"])
    p.select = [_dumps(s) for s in shell["select"]]
    p.sel_nodes = shell["select"]
    p.group = gs
    w = shell["where"]
    if isinstance(w, dict):
        kids = w.get("children") if w.get("type") == "CONJUNCTION_AND" else None
        conj = kids if isinstance(kids, list) else [w]
        p.where_conj = {_dumps(k): k for k in conj}
    p.aliases = aliases
    p.parts = (
        _dumps(shell["from"]),
        _dumps(shell["cte"]),
        _dumps(shell["where"]),
        _dumps(gs),
        _dumps(shell["having"]),
        str(p.distinct),
    )
    for e, (_, o) in zip(shell["order"], order, strict=True):
        direction = "DESC" if o.get("type") == "DESCENDING" else "ASC"
        nulls = "FIRST" if o.get("null_order") == "NULLS FIRST" else "LAST"
        p.order.append((_dumps(e), direction, nulls))
    return p


# --- derivability ---------------------------------------------------------------------------


def check_derivable(q: Parsed, c: Parsed) -> tuple[list[int] | None, str | None]:
    """(mapping Q column -> C column, None) if Q is derivable from C, else (None, reason).

    Callers guarantee q.core_key == c.core_key.
    """
    cols: dict[str, int] = {}
    for i, s in enumerate(c.select):
        cols.setdefault(s, i)
    mapping: list[int] = []
    for s in q.select:
        if s not in cols:
            return None, "select not subset"
        mapping.append(cols[s])
    if q.distinct and len(set(q.select)) != len(set(c.select)):
        return None, "select not subset (DISTINCT)"
    if q.parts[3] == "[]" and q.has_agg != c.has_agg:
        return None, "select not subset (aggregate vs plain)"
    if c.offset is not None:
        return None, "limit/order mismatch (C has OFFSET)"
    if c.limit is None:
        qset = set(q.select)
        if any(k not in qset for k, _, _ in q.order):
            return None, "limit/order mismatch (ORDER BY key not selected)"
    else:
        if q.limit is None or q.limit > c.limit:
            return None, "limit/order mismatch (Q limit larger or absent)"
        if q.offset is not None:
            return None, "limit/order mismatch (OFFSET with C limit)"
        if q.order != c.order:
            return None, "limit/order mismatch (different ORDER BY)"
    return mapping, None


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def build_rewrite(
    q: Parsed, c: Parsed, mapping: list[int], q_names: list[str], where: str | None = None
) -> str:
    sel = ", ".join(f'"c{ci}" AS {_q(n)}' for ci, n in zip(mapping, q_names, strict=True))
    if c.limit is None and q.order:
        idx = {s: ci for s, ci in zip(q.select, mapping, strict=True)}
        keys = [f'"v"."c{idx[k]}" {d} NULLS {nl}' for k, d, nl in q.order]
        order = " ORDER BY " + ", ".join([*keys, '"v"."__i"'])
    else:
        order = ' ORDER BY "v"."__i"'
    lim = ""
    if q.limit is not None or q.offset is not None:
        lim = f" LIMIT {q.limit if q.limit is not None else BIG_LIMIT}"
        if q.offset is not None:
            lim += f" OFFSET {q.offset}"
    wh = f" WHERE {where}" if where else ""
    return f'SELECT {sel} FROM "v"{wh}{order}{lim}'


def run_rewrite(sql: str, c_table: pa.Table) -> pa.Table:
    t = c_table.rename_columns([f"c{i}" for i in range(c_table.num_columns)])
    t = t.append_column("__i", pa.array(range(t.num_rows), pa.int64()))
    con = duckdb.connect(":memory:")
    try:
        con.register("v", t)
        return con.sql(sql).to_arrow_table()
    finally:
        con.close()


# --- extra rules: "filter" and "rollup" ----------------------------------------------------

RULES = ("project", "filter", "rollup", "filter+rollup")
TOLERANCE = {
    "project": REL_TOL,
    "filter": REL_TOL,
    "rollup": REL_TOL_REAGG,
    "filter+rollup": REL_TOL_REAGG,
}
_NO_HAVING = _dumps(None)
_ROLLUP_FUNCS = frozenset({"count_star", "count", "sum", "min", "max", "avg"})
_FAIL = object()


@dataclass
class Plan:
    rule: str
    build: Callable[[list[str]], str]


def _first_index(c: Parsed) -> dict[str, int]:
    idx: dict[str, int] = {}
    for i, s in enumerate(c.select):
        idx.setdefault(s, i)
    return idx


def _translate(o: Any, avail: dict[str, int]) -> Any:
    """Replace sub-expressions that are C output columns by column refs; _FAIL if impossible."""
    if isinstance(o, list):
        out_l = []
        for x in o:
            r = _translate(x, avail)
            if r is _FAIL:
                return _FAIL
            out_l.append(r)
        return out_l
    if not isinstance(o, dict):
        return o
    cls = o.get("class")
    if cls:
        k = _dumps(_noalias(o))
        if k in avail:
            return {
                "class": "COLUMN_REF",
                "type": "COLUMN_REF",
                "alias": "",
                "column_names": [f"c{avail[k]}"],
            }
        if cls in ("COLUMN_REF", "SUBQUERY", "STAR", "WINDOW"):
            return _FAIL
    out: dict[str, Any] = {}
    for key, v in o.items():
        r = _translate(v, avail)
        if r is _FAIL:
            return _FAIL
        out[key] = r
    return out


def _deparse_where(pred: dict[str, Any]) -> str:
    stmt = fp._strip_and_lower(fp.parse('SELECT 1 FROM "v" WHERE 1')[0])
    stmt["node"]["where_clause"] = pred
    payload = json.dumps({"error": False, "statements": [stmt]})
    with fp._PARSER_LOCK:
        text = fp._PARSER.execute("SELECT json_deserialize_sql(?)", [payload]).fetchone()[0]  # type: ignore[index]
    return text.split(" WHERE ", 1)[1]


def _filter_where(q: Parsed, c: Parsed, aggregated: bool) -> tuple[str | None, str | None, bool]:
    """(where sql, failure reason, reached). C's conjuncts must be a subset of Q's; Q's extra
    conjuncts may only use C output columns (group keys when C is aggregated)."""
    extras = [k for k in q.where_conj if k not in c.where_conj]
    if not set(c.where_conj) <= set(q.where_conj) or not extras:
        return None, None, False
    idx = _first_index(c)
    keys = set(c.group)
    avail = {
        k: i
        for k, i in idx.items()
        if c.sel_nodes[i].get("class") != "CONSTANT" and (not aggregated or k in keys)
    }
    preds = []
    for k in extras:
        t = _translate(q.where_conj[k], avail)
        if t is _FAIL:
            why = (
                "extra predicate not on C group keys"
                if aggregated
                else "extra predicate not on C output columns"
            )
            return None, why, True
        preds.append(t)
    node = (
        preds[0]
        if len(preds) == 1
        else {"class": "CONJUNCTION", "type": "CONJUNCTION_AND", "alias": "", "children": preds}
    )
    try:
        return _deparse_where(node), None, True
    except (duckdb.Error, IndexError, TypeError):
        return None, "predicate could not be rewritten", True


def plan_filter(q: Parsed, c: Parsed) -> Plan | str | None:
    """None: rule not applicable; str: applicable but failed (reason); Plan: derivable."""
    if q.parts[:2] != c.parts[:2] or q.parts[3:] != c.parts[3:]:
        return None
    if c.limit is not None or c.offset is not None:
        return None
    where, why, reached = _filter_where(q, c, bool(c.group) or c.has_agg)
    if not reached:
        return None
    if why:
        return why
    mapping, why = check_derivable(q, c)
    if mapping is None:
        return why
    return Plan("filter", lambda names: build_rewrite(q, c, mapping, names, where))


def _has_agg(node: Any) -> bool:
    aggs = _aggregate_names()
    return any(
        n.get("class") == "FUNCTION" and n.get("function_name") in aggs for n in fp._walk(node)
    )


def _variant(node: dict[str, Any], fn: str) -> str:
    n = copy.deepcopy(node)
    n["function_name"] = fn
    n["qualified_name"] = {"path": [fn]}
    return _dumps(n)


def _rebuild_agg(node: dict[str, Any], idx: dict[str, int]) -> tuple[str | None, str | None]:
    """SQL over cached columns that recomputes aggregate `node`, or (None, reason)."""
    name = node.get("function_name")
    if node.get("class") != "FUNCTION" or name not in _aggregate_names():
        if _has_agg(node):
            return None, "expression over aggregates not rebuildable"
        return None, "non-aggregate select not a Q key"
    if name not in _ROLLUP_FUNCS:
        return None, f"{name} not rebuildable"
    if node.get("distinct"):
        return None, f"{name}(DISTINCT) not rebuildable"
    if node.get("filter") or (node.get("order_bys") or {}).get("orders"):
        return None, f"{name} with FILTER/ORDER BY not rebuildable"

    def col(i: int) -> str:
        return f'"v"."c{i}"'

    if name == "avg":
        si, ni = idx.get(_variant(node, "sum")), idx.get(_variant(node, "count"))
        if si is None or ni is None:
            return None, "avg needs sum(x) and count(x) in C"
        return f"CAST(sum({col(si)}) AS DOUBLE) / NULLIF(sum({col(ni)}), 0)", None
    i = idx.get(_dumps(node))
    if i is None:
        return None, f"C lacks {name}"
    if name in ("count", "count_star"):
        return f"CAST(coalesce(sum({col(i)}), 0) AS BIGINT)", None
    return f"{name}({col(i)})", None


def _rollup_reached(q: Parsed, c: Parsed) -> bool:
    if q.distinct or c.distinct or not c.group:
        return False
    if c.limit is not None or c.offset is not None:
        return False
    if c.parts[4] != _NO_HAVING or q.parts[4] != _NO_HAVING:
        return False
    if q.group:
        return set(q.group) < set(c.group)
    return q.has_agg


def _plan_rollup(q: Parsed, c: Parsed, where: str | None, rule: str) -> Plan | str:
    idx = _first_index(c)
    for k in q.group:
        if k not in idx:
            return "Q key not in C select"
    keys = set(q.group)
    exprs: list[str] = []
    for node, s in zip(q.sel_nodes, q.select, strict=True):
        if s in keys:
            exprs.append(f'"v"."c{idx[s]}"')
            continue
        sql, why = _rebuild_agg(node, idx)
        if sql is None:
            return why or "not rebuildable"
        exprs.append(sql)
    pos = {s: i for i, s in enumerate(q.select)}
    if any(k not in pos for k, _, _ in q.order):
        return "ORDER BY key not selected"

    def build(names: list[str]) -> str:
        sel = ", ".join(f"{e} AS {_q(n)}" for e, n in zip(exprs, names, strict=True))
        sql = f'SELECT {sel} FROM "v"'
        if where:
            sql += f" WHERE {where}"
        if q.group:
            sql += " GROUP BY " + ", ".join(f'"v"."c{idx[k]}"' for k in q.group)
        if q.order:
            sql += " ORDER BY " + ", ".join(f"{pos[k] + 1} {d} NULLS {nl}" for k, d, nl in q.order)
        if q.limit is not None or q.offset is not None:
            sql += f" LIMIT {q.limit if q.limit is not None else BIG_LIMIT}"
            if q.offset is not None:
                sql += f" OFFSET {q.offset}"
        return sql

    return Plan(rule, build)


def plan_rollup(q: Parsed, c: Parsed) -> Plan | str | None:
    if q.parts[:3] != c.parts[:3] or not _rollup_reached(q, c):
        return None
    return _plan_rollup(q, c, None, "rollup")


def plan_filter_rollup(q: Parsed, c: Parsed) -> Plan | str | None:
    if q.parts[:2] != c.parts[:2] or not _rollup_reached(q, c):
        return None
    where, why, reached = _filter_where(q, c, True)
    if not reached:
        return None
    if why:
        return why
    return _plan_rollup(q, c, where, "filter+rollup")


# --- verification ---------------------------------------------------------------------------


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float, Decimal)):
        return float(v)
    return None


def _eq(a: Any, b: Any, tol: float = REL_TOL) -> bool:
    if a is None or b is None:
        return a is None and b is None
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        if math.isnan(na) or math.isnan(nb):
            return math.isnan(na) and math.isnan(nb)
        return math.isclose(na, nb, rel_tol=tol, abs_tol=ABS_TOL)
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return len(a) == len(b) and all(_eq(x, y, tol) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_eq(a[k], b[k], tol) for k in a)
    return bool(a == b)


def _skey(v: Any) -> str:
    n = _num(v)
    if n is not None:
        return "nan" if math.isnan(n) else f"{n:.6g}"
    return repr(v)


def _rows(t: pa.Table) -> list[tuple[Any, ...]]:
    cols = [c.to_pylist() for c in t.columns]
    return list(zip(*cols, strict=True)) if cols else [() for _ in range(t.num_rows)]


def _row_eq(a: tuple[Any, ...], b: tuple[Any, ...], tol: float = REL_TOL) -> bool:
    return len(a) == len(b) and all(_eq(x, y, tol) for x, y in zip(a, b, strict=True))


def _multiset_eq(a: list[tuple[Any, ...]], b: list[tuple[Any, ...]], tol: float = REL_TOL) -> bool:
    if len(a) != len(b):
        return False
    ka = sorted(a, key=lambda r: tuple(_skey(v) for v in r))
    kb = sorted(b, key=lambda r: tuple(_skey(v) for v in r))
    return all(_row_eq(x, y, tol) for x, y in zip(ka, kb, strict=True))


def verify(q: Parsed, derived: pa.Table, actual: pa.Table, tol: float = REL_TOL) -> str:
    """derived_ok | derived_tie | derived_wrong (floats compared at relative tolerance `tol`)."""
    if derived.column_names != actual.column_names:
        return "derived_wrong"
    d, a = _rows(derived), _rows(actual)
    if len(d) != len(a):
        return "derived_wrong"
    if q.order:
        if all(_row_eq(x, y, tol) for x, y in zip(d, a, strict=True)):
            return "derived_ok"
        sel = {s: i for i, s in enumerate(q.select)}
        if any(k not in sel for k, _, _ in q.order):
            return "derived_wrong"
        kp = [sel[k] for k, _, _ in q.order]
        dk = [tuple(r[i] for i in kp) for r in d]
        ak = [tuple(r[i] for i in kp) for r in a]
        if not all(_row_eq(x, y, tol) for x, y in zip(dk, ak, strict=True)):
            return "derived_wrong"
        # same key sequence: compare per-key-group multisets; the last group may differ if cut
        groups: list[tuple[list[int], tuple[Any, ...]]] = []
        for i, k in enumerate(ak):
            if groups and _row_eq(groups[-1][1], k, tol):
                groups[-1][0].append(i)
            else:
                groups.append(([i], k))
        cut = q.limit is not None and len(a) >= q.limit
        for gi, (idxs, _) in enumerate(groups):
            if cut and gi == len(groups) - 1:
                continue
            if not _multiset_eq([d[i] for i in idxs], [a[i] for i in idxs], tol):
                return "derived_wrong"
        return "derived_tie"
    if _multiset_eq(d, a, tol):
        return "derived_ok"
    return "derived_tie" if q.limit is not None else "derived_wrong"


def diff_report(q: Parsed, derived: pa.Table, actual: pa.Table) -> dict[str, Any]:
    """Why a derived table differs: float_artifact is True when every difference is numeric.

    max_rel_diff is the largest relative numeric difference over row-aligned cells (rows aligned
    as returned if Q has ORDER BY, else sorted); None when the shapes do not line up.
    """
    if derived.column_names != actual.column_names or derived.num_rows != actual.num_rows:
        return {"float_artifact": False, "max_rel_diff": None}
    d, a = _rows(derived), _rows(actual)
    if not q.order:
        d = sorted(d, key=lambda r: tuple(_skey(v) for v in r))
        a = sorted(a, key=lambda r: tuple(_skey(v) for v in r))
    structural, worst = False, 0.0
    for rd, ra in zip(d, a, strict=True):
        for x, y in zip(rd, ra, strict=True):
            nx, ny = _num(x), _num(y)
            if nx is not None and ny is not None and not (math.isnan(nx) or math.isnan(ny)):
                den = max(abs(nx), abs(ny))
                worst = max(worst, abs(nx - ny) / den if den else 0.0)
            elif not _eq(x, y):
                structural = True
    return {"float_artifact": (not structural) and worst > 0, "max_rel_diff": worst}


# --- replay ---------------------------------------------------------------------------------


@dataclass
class Entry:
    qid: str
    parsed: Parsed
    ref: Path
    nrows: int


def _load(path: Path) -> pa.Table:
    return pa.ipc.open_file(pa.BufferReader(path.read_bytes())).read_all()


def _read_log(seed_dir: Path) -> list[dict[str, Any]]:
    rows = []
    with open(seed_dir / "query_log.jsonl", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    rows.sort(key=lambda r: r.get("ts") or 0.0)
    return rows


_PART_NAMES = ("FROM", "CTE", "WHERE", "GROUP BY", "HAVING", "DISTINCT")
_SAVED = "scan_saved"


def _rank(reason: str) -> int:
    return 1 if reason.startswith("limit/order") else 0


def replay_seed(seed_dir: str | Path) -> dict[str, Any]:
    seed_dir = Path(seed_dir)
    rows = _read_log(seed_dir)
    seen_fp: set[str] = set()
    entries_by_core: dict[str, list[Entry]] = {}
    entries: list[Entry] = []
    partial: list[set[str]] = [set() for _ in _PART_NAMES]
    counts: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    rules: dict[str, Counter[str]] = {r: Counter() for r in RULES}
    wrong: list[dict[str, Any]] = []
    scan_exact = scan_total = 0
    n = 0
    for r in rows:
        ref = r.get("result_ref")
        if r.get("outcome") != "executed" or not ref:
            continue
        rpath = seed_dir / ref
        if not rpath.exists():
            continue
        n += 1
        sql = r["sql"]
        scanned = int(r.get("actual_scan_rows") or 0)
        scan_total += scanned
        qp = analyze(sql)
        cacheable = r.get("cacheable") is not False and qp.reason != "not cacheable"
        fpx = r.get("fp_exact")
        if cacheable and fpx and fpx in seen_fp:
            counts["exact"] += 1
            scan_exact += scanned
        elif cacheable and qp.ok:
            rule, kind, reason = _try_derive(
                qp, entries_by_core, entries, partial, rpath, sql, wrong
            )
            if rule is None:
                counts["miss"] += 1
                reasons[reason] += 1
            else:
                rules[rule][kind.removeprefix("derived_")] += 1
                if kind != "derived_wrong":
                    rules[rule][_SAVED] += scanned
        else:
            counts["miss"] += 1
            reasons[f"Q unsupported: {qp.reason}" if cacheable else "Q not cacheable"] += 1
        if cacheable:
            if fpx:
                seen_fp.add(fpx)
            if qp.ok:
                e = Entry(r["query_id"], qp, rpath, int(r.get("rows_returned") or 0))
                entries.append(e)
                entries_by_core.setdefault(qp.core_key, []).append(e)
                for i in range(len(_PART_NAMES)):
                    partial[i].add("\x00".join(p for j, p in enumerate(qp.parts) if j != i))
    rule_out = {
        r: {
            "ok": c["ok"],
            "tie": c["tie"],
            "wrong": c["wrong"],
            "hits": c["ok"] + c["tie"] + c["wrong"],
            _SAVED: c[_SAVED],
        }
        for r, c in rules.items()
    }
    extra_hits = sum(rule_out[r]["hits"] for r in RULES if r != "project")
    return {
        "queries": n,
        "exact": counts["exact"],
        # "project" rule (the original derivation rule); the other rules are in "rules"
        "derived_ok": rule_out["project"]["ok"],
        "derived_tie": rule_out["project"]["tie"],
        "derived_wrong": rule_out["project"]["wrong"],
        "miss": counts["miss"],
        "miss_project_only": counts["miss"] + extra_hits,
        "scan_saved_exact": scan_exact,
        "scan_saved_derived": rule_out["project"][_SAVED],
        "scan_total": scan_total,
        "rules": rule_out,
        "reasons": dict(reasons),
        "wrong": wrong,
    }


def _run_plan(
    plan: Plan, c: Entry, qp: Parsed, qpath: Path, sql: str, wrong: list[dict[str, Any]]
) -> tuple[str | None, str, str]:
    actual = _load(qpath)
    try:
        rw = plan.build(actual.column_names)
        derived = run_rewrite(rw, _load(c.ref))
    except (duckdb.Error, pa.ArrowException, KeyError) as e:
        return None, "miss", f"{plan.rule}: rewrite failed: {type(e).__name__}"
    kind = verify(qp, derived, actual, TOLERANCE[plan.rule])
    if kind == "derived_wrong":
        wrong.append(
            {
                "rule": plan.rule,
                "query": sql,
                "cached": c.parsed.sql,
                "rewrite": rw,
                **diff_report(qp, derived, actual),
            }
        )
    return plan.rule, kind, ""


def _try_derive(
    qp: Parsed,
    by_core: dict[str, list[Entry]],
    entries: list[Entry],
    partial: list[set[str]],
    qpath: Path,
    sql: str,
    wrong: list[dict[str, Any]],
) -> tuple[str | None, str, str]:
    """(rule, kind, reason): rule None means miss. Precedence: project, filter, rollup,
    filter+rollup."""
    best: tuple[Entry, list[int]] | None = None
    fail: str | None = None
    for c in by_core.get(qp.core_key, []):
        mapping, why = check_derivable(qp, c.parsed)
        if mapping is None:
            assert why is not None
            if fail is None or _rank(why) > _rank(fail):
                fail = why
            continue
        if best is None or c.nrows < best[0].nrows:
            best = (c, mapping)
    if best is not None:
        c, mapping = best
        plan = Plan("project", lambda names: build_rewrite(qp, c.parsed, mapping, names))
        return _run_plan(plan, c, qp, qpath, sql, wrong)
    rule_fail: str | None = None
    for planner in (plan_filter, plan_rollup, plan_filter_rollup):
        best_p: tuple[Entry, Plan] | None = None
        fails: Counter[str] = Counter()
        for c in entries:
            r = planner(qp, c.parsed)
            if r is None:
                continue
            if isinstance(r, str):
                fails[r] += 1
            elif best_p is None or c.nrows < best_p[0].nrows:
                best_p = (c, r)
        if best_p is not None:
            return _run_plan(best_p[1], best_p[0], qp, qpath, sql, wrong)
        if fails and rule_fail is None:
            name = planner.__name__.removeprefix("plan_").replace("_", "+")
            rule_fail = f"{name}: {fails.most_common(1)[0][0]}"
    if fail is not None:
        return None, "miss", f"same core, {fail}"
    if rule_fail is not None:
        return None, "miss", rule_fail
    for i, name in enumerate(_PART_NAMES):
        key = "\x00".join(p for j, p in enumerate(qp.parts) if j != i)
        if key in partial[i]:
            return None, "miss", f"core differs only in {name}"
    return None, "miss", "no related earlier query"


# --- aggregation / output -------------------------------------------------------------------

_MEAN_KEYS = (
    "queries",
    "exact",
    "derived_ok",
    "derived_tie",
    "derived_wrong",
    "miss",
    "miss_project_only",
    "scan_saved_exact",
    "scan_saved_derived",
    "scan_total",
)


def replay_condition(cond_dir: str | Path) -> dict[str, Any]:
    cond_dir = Path(cond_dir)
    seeds = sorted(p for p in cond_dir.glob("seed*") if (p / "query_log.jsonl").exists())
    per_seed = [replay_seed(s) for s in seeds]
    k = max(len(per_seed), 1)
    mean: dict[str, Any] = {key: sum(s[key] for s in per_seed) / k for key in _MEAN_KEYS}
    live = [s for s in per_seed if s["queries"]]

    def pct(f: Any) -> float:
        return sum(100.0 * f(s) / s["queries"] for s in live) / len(live) if live else 0.0

    mean["exact_pct"] = pct(lambda s: s["exact"])
    mean["derived_pct"] = pct(lambda s: s["derived_ok"] + s["derived_tie"] + s["derived_wrong"])
    mean["miss_pct"] = pct(lambda s: s["miss"])
    mean["miss_project_only_pct"] = pct(lambda s: s["miss_project_only"])
    mean["rules"] = {
        r: {
            f: sum(s["rules"][r][f] for s in per_seed) / k
            for f in ("hits", "ok", "tie", "wrong", _SAVED)
        }
        | {"hits_pct": pct(lambda s, r=r: s["rules"][r]["hits"])}
        for r in RULES
    }
    reasons: Counter[str] = Counter()
    for s in per_seed:
        reasons.update(s["reasons"])
    return {
        "seeds": len(per_seed),
        "mean": mean,
        "reasons_top10": reasons.most_common(10),
        "derived_wrong": [w for s in per_seed for w in s["wrong"]],
        "per_seed": [{k: v for k, v in s.items() if k not in ("wrong",)} for s in per_seed],
    }


def replay_run(run_dir: str | Path, conditions: list[str]) -> dict[str, Any]:
    run_dir = Path(run_dir)
    return {c: replay_condition(run_dir / c) for c in conditions}


def format_markdown(result: dict[str, Any]) -> str:
    lines = [
        "| cond | seeds | queries | exact % | project % | project ok / tie / wrong | "
        "miss % (project only) | miss % (all rules) | scan saved (exact) | scan total |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for cond, r in result.items():
        m = r["mean"]
        lines.append(
            f"| {cond} | {r['seeds']} | {m['queries']:.1f} | {m['exact_pct']:.1f} | "
            f"{m['derived_pct']:.1f} | {m['derived_ok']:.1f} / {m['derived_tie']:.1f} / "
            f"{m['derived_wrong']:.1f} | {m['miss_project_only_pct']:.1f} | "
            f"{m['miss_pct']:.1f} | {m['scan_saved_exact']:,.0f} | {m['scan_total']:,.0f} |"
        )
    lines += [
        "",
        "Per rule (each query attributed to the first rule that applies: project, filter, "
        "rollup, filter+rollup; means over seeds):",
        "",
        "| cond | rule | hits | hits % | ok | tie | wrong | extra scan rows saved |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for cond, r in result.items():
        for rule, v in r["mean"]["rules"].items():
            lines.append(
                f"| {cond} | {rule} | {v['hits']:.1f} | {v['hits_pct']:.1f} | {v['ok']:.1f} | "
                f"{v['tie']:.1f} | {v['wrong']:.1f} | {v[_SAVED]:,.0f} |"
            )
    for cond, r in result.items():
        lines.append(f"\nTop miss reasons, condition {cond} (summed over seeds):")
        for reason, cnt in r["reasons_top10"]:
            lines.append(f"- {cnt}  {reason}")
        if not r["reasons_top10"]:
            lines.append("- (none)")
        if r["derived_wrong"]:
            lines.append(f"\nderived_wrong, condition {cond} ({len(r['derived_wrong'])}):")
            for w in r["derived_wrong"]:
                mrd = w.get("max_rel_diff")
                lines.append(
                    f"- [{w['rule']}] float_artifact={w.get('float_artifact')} "
                    f"max_rel_diff={mrd if mrd is None else format(mrd, '.3g')}\n"
                    f"  Q: {w['query']}\n  C: {w['cached']}\n  rewrite: {w['rewrite']}"
                )
    return "\n".join(lines)
