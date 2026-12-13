"""Derivation cache, "project" rule (Phase 4): answer a cache miss Q from a cached result C.

C qualifies when it has the same canonical core (FROM / CTEs / WHERE / GROUP BY / HAVING /
DISTINCT), Q's select expressions are a subset of C's (renames and reordering allowed) and
ORDER BY / LIMIT are compatible. The answer is computed by re-projecting C's stored Arrow table
through SQL run by `Backend.derive` (C registered as `cached`); the engine never imports duckdb.

Measured offline (bench/legacy/replay.py) on real agent logs with 0 wrong answers. Q's output column
names come from binding Q (Plan.output_columns); nothing is executed over base tables.
"""

from __future__ import annotations

import copy
import functools
import json
from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa

from ukaidb.engine import fingerprint as fp

VIEW = "cached"  # name the source table is registered under by Backend.derive
DATE_PART_FUNCS = frozenset({"year", "month", "day", "hour", "minute", "second", "quarter"})
BIG_LIMIT = 9223372036854775807


@functools.lru_cache(maxsize=1)
def _aggregate_names() -> frozenset[str]:
    return fp.aggregate_function_names() | {"count_star"}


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
    return f'SELECT {sel} FROM "{VIEW}" AS "v"{wh}{order}{lim}'


def source_for_rewrite(c_table: pa.Table) -> pa.Table:
    """C's table with positional column names c0..cN (names may repeat) plus a row index __i."""
    t = c_table.rename_columns([f"c{i}" for i in range(c_table.num_columns)])
    return t.append_column("__i", pa.array(range(t.num_rows), pa.int64()))


def usable_names(names: list[str]) -> bool:
    """Output names must be unique (case-insensitive), or the rewrite could rename them."""
    return len({n.lower() for n in names}) == len(names)
