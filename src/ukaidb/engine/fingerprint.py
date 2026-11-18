"""Query fingerprinting on top of DuckDB's own parser (json_serialize_sql).

`exact` is equal only for queries whose canonical ASTs (and params) are equal. Canonicalization
is deliberately conservative: when in doubt the AST is left unchanged (a cache miss is cheap,
a wrong cache hit is not). `shape` additionally erases literals, params and LIMIT/OFFSET values.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any

import duckdb

from ukaidb.engine.errors import UkaiError
from ukaidb.engine.types import Fingerprint

_PARSER = duckdb.connect(":memory:")
_PARSER_LOCK = threading.Lock()

_LOC_KEYS = frozenset({"query_location", "query_location_length"})
_IDENT_KEYS = frozenset({"table_name", "schema_name", "catalog_name", "function_name"})
_TABLE_REF_TYPES = frozenset(
    {"BASE_TABLE", "SUBQUERY", "TABLE_FUNCTION", "JOIN", "EXPRESSION_LIST", "PIVOT", "SHOW_REF"}
)
_RENAMABLE_REF_TYPES = frozenset({"BASE_TABLE", "SUBQUERY", "TABLE_FUNCTION"})

NONDETERMINISTIC_FUNCTIONS = frozenset(
    {
        "random",
        "now",
        "current_date",
        "current_time",
        "current_timestamp",
        "today",
        "get_current_time",
        "get_current_timestamp",
        "gen_random_uuid",
        "uuid",
        "uuidv4",
        "uuidv7",
        "setseed",
        "nextval",
        "currval",
        "transaction_timestamp",
        "localtime",
        "localtimestamp",
    }
)
# `SELECT current_date` parses as a bare COLUMN_REF, not a FUNCTION.
_NONDETERMINISTIC_COLUMN_REFS = frozenset(
    {"current_date", "current_time", "current_timestamp", "localtime", "localtimestamp"}
)


@functools.lru_cache(maxsize=4096)
def _parse_json(sql: str) -> str:
    with _PARSER_LOCK:
        row = _PARSER.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    return row[0]  # type: ignore[index]


@functools.lru_cache(maxsize=1)
def aggregate_function_names() -> frozenset[str]:
    """Lowercase names of DuckDB's aggregate functions (used by the derivation analysis)."""
    with _PARSER_LOCK:
        rows = _PARSER.execute(
            "SELECT DISTINCT lower(function_name) FROM duckdb_functions() "
            "WHERE function_type = 'aggregate'"
        ).fetchall()
    return frozenset(r[0] for r in rows)


def parse_result(sql: str) -> dict[str, Any]:
    """Raw json_serialize_sql result (fresh copy): {"error": bool, ...}."""
    try:
        return json.loads(_parse_json(sql))
    except duckdb.Error as e:  # pragma: no cover - json_serialize_sql reports errors in-band
        raise UkaiError("sql_error", str(e), hint="Fix the SQL syntax.") from e


def parse(sql: str) -> list[dict[str, Any]]:
    """Parsed statements (fresh copy). Raises sql_error on anything that is not parseable."""
    res = parse_result(sql)
    if res.get("error"):
        raise UkaiError(
            "sql_error",
            str(res.get("error_message", "could not parse SQL")),
            hint="Fix the SQL syntax; only single SELECT statements are supported.",
        )
    stmts = res.get("statements") or []
    if not stmts:
        raise UkaiError("sql_error", "empty SQL statement", hint="Provide a SELECT statement.")
    return stmts


def _dumps(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _is_table_ref(node: dict[str, Any]) -> bool:
    t = node.get("type")
    return "class" not in node and isinstance(t, str) and t in _TABLE_REF_TYPES


def _lower(v: Any) -> Any:
    return v.lower() if isinstance(v, str) else v


# --- passes -------------------------------------------------------------------------------


def _strip_and_lower(o: Any) -> Any:
    """Remove source locations and lowercase identifiers (never string constants)."""
    if isinstance(o, list):
        return [_strip_and_lower(x) for x in o]
    if not isinstance(o, dict):
        return o
    table_ref = _is_table_ref(o)
    out: dict[str, Any] = {}
    for k, v in o.items():
        if k in _LOC_KEYS:
            continue
        if k in _IDENT_KEYS:
            out[k] = _lower(v)
        elif k == "column_names" and isinstance(v, list):
            out[k] = [_lower(x) for x in v]
        elif k == "relation_name":
            out[k] = _lower(v)
        elif k == "qualified_name" and isinstance(v, dict) and isinstance(v.get("path"), list):
            out[k] = {**{kk: _strip_and_lower(vv) for kk, vv in v.items() if kk != "path"}}
            out[k]["path"] = [_lower(x) for x in v["path"]]
        elif k == "alias" and table_ref:
            out[k] = _lower(v)
        elif k == "cte_map" and isinstance(v, dict) and isinstance(v.get("map"), list):
            entries = []
            for e in v["map"]:
                e2 = _strip_and_lower(e)
                if isinstance(e2, dict) and isinstance(e2.get("key"), str):
                    e2["key"] = e2["key"].lower()
                entries.append(e2)
            out[k] = {**{kk: _strip_and_lower(vv) for kk, vv in v.items() if kk != "map"}}
            out[k]["map"] = entries
        else:
            out[k] = _strip_and_lower(v)
    return out


def _walk(o: Any):
    """Depth-first, deterministic (dict insertion order) traversal of all dict nodes."""
    if isinstance(o, dict):
        yield o
        for v in o.values():
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _cte_names(ast: Any) -> set[str]:
    names: set[str] = set()
    for n in _walk(ast):
        cm = n.get("cte_map")
        if isinstance(cm, dict):
            for e in cm.get("map", []):
                if isinstance(e, dict) and isinstance(e.get("key"), str):
                    names.add(e["key"])
    return names


def _base_table_names(ast: Any) -> set[str]:
    return {
        n["table_name"]
        for n in _walk(ast)
        if n.get("type") == "BASE_TABLE"
        and "class" not in n
        and isinstance(n.get("table_name"), str)
    }


def _rename_aliases(ast: Any) -> Any:
    """Rename table aliases to __t{k} when that is provably safe; otherwise leave as-is."""
    refs = [n for n in _walk(ast) if _is_table_ref(n) and n.get("alias")]
    aliases = [n["alias"] for n in refs]
    if len(set(aliases)) != len(aliases):
        return ast  # shadowed / reused alias: scoping would matter, so skip entirely
    tables = _base_table_names(ast)
    if set(aliases) & (_cte_names(ast) | tables):
        return ast
    if any(t.startswith("__t") for t in tables):
        return ast
    mapping: dict[str, str] = {}
    for n in refs:
        if n["type"] in _RENAMABLE_REF_TYPES:
            mapping[n["alias"]] = f"__t{len(mapping)}"
    if not mapping:
        return ast
    for n in _walk(ast):
        if _is_table_ref(n):
            if n.get("alias") in mapping:
                n["alias"] = mapping[n["alias"]]
        elif n.get("class") == "COLUMN_REF":
            cn = n.get("column_names")
            if isinstance(cn, list) and len(cn) >= 2 and cn[0] in mapping:
                cn[0] = mapping[cn[0]]
        elif n.get("class") == "STAR" and n.get("relation_name") in mapping:
            n["relation_name"] = mapping[n["relation_name"]]
    return ast


def _is_conj(n: Any, typ: str) -> bool:
    return isinstance(n, dict) and n.get("type") == typ and n.get("class") == "CONJUNCTION"


def _sort_pass(o: Any) -> Any:
    """Post-order: sort AND/OR children (flattened) and IN-list members (in place)."""
    if isinstance(o, list):
        return [_sort_pass(x) for x in o]
    if not isinstance(o, dict):
        return o
    out = {k: _sort_pass(v) for k, v in o.items()}
    typ = out.get("type")
    kids = out.get("children")
    if out.get("class") == "CONJUNCTION" and typ in ("CONJUNCTION_AND", "CONJUNCTION_OR"):
        flat: list[Any] = []
        for c in kids or []:
            if _is_conj(c, typ) and not c.get("alias"):
                flat.extend(c["children"])  # already sorted/flattened children of c
            else:
                flat.append(c)
        out["children"] = sorted(flat, key=_dumps)
    elif (
        out.get("class") == "OPERATOR"
        and typ in ("COMPARE_IN", "COMPARE_NOT_IN")
        and isinstance(kids, list)
        and kids
    ):
        out["children"] = [kids[0], *sorted(kids[1:], key=_dumps)]
    return out


def _placeholder(o: Any) -> Any:
    """Shape form: literals, params, LIMIT/OFFSET and IN lists erased."""
    if isinstance(o, list):
        return [_placeholder(x) for x in o]
    if not isinstance(o, dict):
        return o
    cls = o.get("class")
    if cls == "CONSTANT":
        return {**o, "literal": "?"}
    if cls == "PARAMETER":
        return {**o, "identifier": "?"}
    out = {k: _placeholder(v) for k, v in o.items()}
    if cls == "OPERATOR" and o.get("type") in ("COMPARE_IN", "COMPARE_NOT_IN"):
        kids = out.get("children")
        if isinstance(kids, list) and kids:
            out["children"] = [
                kids[0],
                {"class": "CONSTANT", "type": "VALUE_CONSTANT", "literal": "?"},
            ]
    if o.get("type") in ("LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER"):
        for k in ("limit", "offset"):
            if out.get(k) is not None:
                out[k] = "?"
    return out


def _tables(ast: Any) -> frozenset[str]:
    return frozenset(_base_table_names(ast) - _cte_names(ast))


def _cacheable(ast: Any) -> bool:
    for n in _walk(ast):
        if n.get("sample") not in (None, {}):
            return False
        fn = n.get("function_name")
        if isinstance(fn, str) and fn.lower() in NONDETERMINISTIC_FUNCTIONS:
            return False
        if n.get("class") == "COLUMN_REF":
            cn = n.get("column_names")
            if isinstance(cn, list) and len(cn) == 1 and cn[0] in _NONDETERMINISTIC_COLUMN_REFS:
                return False
    return True


def _output_name_parts(raw: Any) -> list[str]:
    """Original-case identifiers/literals of unaliased, non-trivial top-level select items.

    DuckDB names such columns from the expression text with identifier case preserved
    (`sum(FARE)`), so the case must stay part of `exact`. Plain COLUMN_REF and STAR items take
    catalog names and are skipped.
    """
    node = raw.get("node") if isinstance(raw, dict) else None
    while isinstance(node, dict) and node.get("type") != "SELECT_NODE":
        kids = node.get("children")
        node = kids[0] if isinstance(kids, list) and kids else node.get("left")
    parts: list[str] = []
    for item in (node or {}).get("select_list", []):
        if not isinstance(item, dict) or item.get("alias"):
            continue
        if item.get("class") in ("COLUMN_REF", "STAR"):
            continue
        for n in _walk(item):
            cn = n.get("column_names")
            if isinstance(cn, list) and cn:
                parts.append(str(cn[-1]))
            lit = n.get("literal")
            if isinstance(lit, dict) and "text" in lit:
                parts.append(str(lit["text"]))
        parts.append("|")  # item separator
    return parts


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def fingerprint(sql: str, params: list | None = None) -> Fingerprint:
    stmts = parse(sql)
    if len(stmts) > 1:
        raise UkaiError(
            "sql_error", "multiple statements", hint="Send exactly one SELECT statement."
        )
    names = _output_name_parts(stmts[0])
    pre = _strip_and_lower(copy.deepcopy(stmts[0]))
    pre = _rename_aliases(pre)
    canon = _dumps(_sort_pass(copy.deepcopy(pre)))
    shape = _dumps(_sort_pass(_placeholder(pre)))
    p = list(params) if params else []
    exact = _h(canon + "|" + json.dumps(p, default=str) + "|" + json.dumps(names))
    return Fingerprint(
        exact=exact,
        shape=_h(shape),
        tables=_tables(pre),
        cacheable=_cacheable(pre),
        canonical=canon,
    )


@dataclass(frozen=True)
class QueryFeatures:
    """Syntactic facts for lint, read from the same json_serialize_sql AST."""

    has_where: bool  # some SELECT in the statement has a WHERE clause
    select_star: bool  # some SELECT lists `*` or `t.*`
    has_limit: bool  # the outermost query has a LIMIT


def query_features(sql: str) -> QueryFeatures:
    stmt = parse(sql)[0]
    nodes = list(_walk(stmt))
    top = stmt.get("node") if isinstance(stmt, dict) else None
    mods = (top or {}).get("modifiers") or []
    return QueryFeatures(
        has_where=any(n.get("where_clause") for n in nodes),
        select_star=any(
            n.get("class") == "STAR" and not n.get("columns")
            for item in nodes
            for n in (item.get("select_list") or [])
            if isinstance(n, dict)
        ),
        has_limit=any(isinstance(m, dict) and m.get("type") == "LIMIT_MODIFIER" for m in mods),
    )
