"""Semantic guards (Phase 10): a governed catalog plus advisory checks on a query's AST.

`check_sql(sql, catalog)` reads DuckDB's JSON AST (through engine/fingerprint.py) and reports
four kinds of likely-wrong-answer patterns: required_filter, currency_mix, deprecated_column and
fanout. Checks are advisory: they never change a query, its rows or its cache keys.

Principle: when unsure, stay silent. Anything the analysis cannot resolve (ambiguous columns,
unknown tables, relations of unknown key, odd join types) suppresses the check instead of
guessing. A false alarm costs the agent tokens and trust; a miss only costs recall.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ukaidb.engine import fingerprint as fp

AGG_FUNCS = frozenset({"sum", "avg", "count"})
_ROW_CHANGING = frozenset({"unnest", "generate_series", "range"})
_MEMO_MAX = 4096


def _canon(spec: Any) -> str:
    return json.dumps(spec, sort_keys=True, separators=(",", ":"))


def _lc(s: Any) -> str:
    return str(s).lower()


# ---------- catalog ----------


class Catalog:
    """The governed catalog (see bench/commerce_catalog.json for the shape)."""

    def __init__(self, spec: dict[str, Any]) -> None:
        text = _canon(spec)
        self.spec: dict[str, Any] = json.loads(text)
        self.hash: str = hashlib.sha256(text.encode()).hexdigest()[:16]
        s = self.spec
        self.docs_mode: str = s.get("docs_mode", "full")
        if self.docs_mode not in ("full", "lean"):
            raise ValueError(f"unknown docs_mode {self.docs_mode!r}; expected 'full' or 'lean'")
        self.tables: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        for name, t in (s.get("tables") or {}).items():
            cols = frozenset(_lc(c) for c in (t.get("columns") or {}))
            pk = frozenset(_lc(c) for c in (t.get("primary_key") or []))
            self.tables[_lc(name)] = (cols, pk)
        self.scd: dict[str, tuple[frozenset[str], str, str]] = {
            _lc(t): (
                frozenset(_lc(c) for c in (d.get("key") or [])),
                _lc(d.get("valid_from", "")),
                _lc(d.get("valid_to", "")),
            )
            for t, d in (s.get("scd") or {}).items()
        }
        self.rules: list[tuple[str, tuple[str, ...], str]] = [
            (
                _lc(r["column"]),
                tuple(_lc(m) for m in r.get("measures", [])),
                str(r.get("description", "")),
            )
            for r in (s.get("required_filters") or [])
        ]
        money = s.get("money") or {}
        self.money_cols = frozenset(_lc(c) for c in money.get("columns", []))
        self.currency_col: str | None = (
            _lc(money["currency_column"]) if money.get("currency_column") else None
        )
        self.rates_table: str | None = (
            _lc(money["rates_table"]) if money.get("rates_table") else None
        )
        self.deprecated: dict[str, str] = {
            _lc(k): str(v) for k, v in (s.get("deprecated") or {}).items()
        }
        self._memo: dict[str, tuple[Check, ...]] = {}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Catalog:
        return cls(d)

    @classmethod
    def load(cls, path: str | Path) -> Catalog:
        return cls(json.loads(Path(path).read_text()))

    def describe(self) -> str:
        """Deterministic prose for the agent: tables, columns, definitions and rules."""
        s = self.spec
        out: list[str] = ["Governed data catalog."]
        if s.get("reporting_timezone"):
            out.append(f"Reporting timezone: {s['reporting_timezone']}.")
        if s.get("fiscal_year_start_month"):
            out.append(
                f"Fiscal year starts in month {s['fiscal_year_start_month']} "
                "and is named by the calendar year in which it ends."
            )
        defs = s.get("definitions") or {}
        if defs:
            out += ["", "Definitions:"]
            out += [f"- {k}: {defs[k]}" for k in sorted(defs)]
        tables = s.get("tables") or {}
        if tables:
            out += ["", "Tables:"]
            for name in sorted(tables):
                t = tables[name]
                pk = ", ".join(t.get("primary_key") or []) or "none"
                out.append(
                    f"{name}: {t.get('description', '')} Grain: {t.get('grain', '')}. "
                    f"Primary key: {pk}."
                )
                cols = t.get("columns") or {}
                out += [f"  - {c}: {cols[c]}" for c in sorted(cols)]
        if self.docs_mode == "lean":
            return "\n".join(out)
        scd = s.get("scd") or {}
        if scd:
            out += ["", "History (slowly changing) tables:"]
            for name in sorted(scd):
                d = scd[name]
                out.append(
                    f"- {name}: one row per ({', '.join(d.get('key', []))}) per interval "
                    f"between {d.get('valid_from')} and {d.get('valid_to')}. Join on the key "
                    f"and also restrict to the interval that covers the event time, or a "
                    f"row is matched once per interval."
                )
        rules = s.get("required_filters") or []
        if rules:
            out += ["", "Required filters:"]
            for r in sorted(rules, key=lambda r: r["column"]):
                out.append(
                    f"- When aggregating {', '.join(sorted(r.get('measures', [])))}, "
                    f"filter on {r['column']}: {r.get('description', '')}"
                )
        money = s.get("money") or {}
        if money:
            out += [
                "",
                "Money:",
                f"- Amounts in {', '.join(sorted(money.get('columns', [])))} are in the "
                f"local currency named by {money.get('currency_column')}. Do not add or "
                f"average them across currencies; convert with {money.get('rates_table')} "
                "or restrict to one currency.",
            ]
        dep = s.get("deprecated") or {}
        if dep:
            out += ["", "Deprecated columns:"]
            out += [f"- {k} is deprecated; use {dep[k]}." for k in sorted(dep)]
        return "\n".join(out)


# ---------- check ----------


@dataclass(frozen=True)
class Check:
    check: str
    message: str
    hint: str
    evidence: dict[str, Any] = field(default_factory=dict)
    severity: str = "warn"

    def to_dict(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "severity": self.severity,
            "message": self.message,
            "hint": self.hint,
            "evidence": dict(self.evidence),
        }


# ---------- analysis structures ----------


@dataclass(eq=False)
class _Rel:
    """One relation in a SELECT scope (base table, CTE reference or derived table)."""

    alias: str
    cols: frozenset[str] | None  # None = unknown column set
    key: frozenset[str] | None  # None = unknown key; frozenset() = at most one row
    lineage: dict[str, tuple[str, str]]  # column -> (catalog table, column) when pass-through
    table: str | None = None  # catalog table name for a base catalog table

    def label(self) -> str:
        return self.table or self.alias or "?"


@dataclass
class _Ref:
    rel: _Rel
    col: str

    @property
    def qual(self) -> str | None:
        lin = self.rel.lineage.get(self.col)
        return f"{lin[0]}.{lin[1]}" if lin else None


@dataclass
class _Agg:
    fn: str
    refs: list[_Ref] = field(default_factory=list)
    unsure: bool = False  # some column in the argument could not be resolved


@dataclass
class _Scope:
    env: dict[str, _Rel]
    rels: list[_Rel] = field(default_factory=list)
    aggs: list[_Agg] = field(default_factory=list)
    unsure: bool = False
    sel_aliases: set[str] = field(default_factory=set)
    skip_alias: bool = False  # unqualified names matching a select alias are not columns
    using: list[tuple[list[_Rel], list[_Rel], list[str]]] = field(default_factory=list)


def _conjuncts(e: Any):
    if isinstance(e, dict) and e.get("type") == "CONJUNCTION_AND":
        for c in e.get("children") or []:
            yield from _conjuncts(c)
    elif isinstance(e, dict):
        yield e


class _Analyzer:
    def __init__(self, cat: Catalog) -> None:
        self.cat = cat
        self.aggs: list[_Agg] = []
        self.pred_cols: set[str] = set()  # catalog columns referenced by any predicate
        self.pred_unresolved: set[str] = set()  # column names of unresolved predicate refs
        self.currency_eq = False
        self.rates_seen = False
        self.dep: set[str] = set()
        self.fanout: list[Check] = []
        self._agg_names = fp.aggregate_function_names() | {"count_star"}

    # ----- relations -----

    def _base_rel(self, table: str, alias: str) -> _Rel:
        cols, pk = self.cat.tables[table]
        return _Rel(alias, cols, pk or None, {c: (table, c) for c in cols}, table)

    def _from(
        self, t: Any, scope: _Scope, outer: list[_Scope], conds: list[Any], env: dict[str, _Rel]
    ) -> None:
        if not isinstance(t, dict):
            return
        typ = t.get("type")
        if typ == "EMPTY":
            return
        if typ == "JOIN":
            if t.get("ref_type") not in ("REGULAR", "CROSS"):
                scope.unsure = True  # ASOF / POSITIONAL / NATURAL / LATERAL
            n0 = len(scope.rels)
            self._from(t.get("left"), scope, outer, conds, env)
            n1 = len(scope.rels)
            self._from(t.get("right"), scope, outer, conds, env)
            if t.get("condition"):
                conds.append(t["condition"])
            if t.get("using_columns"):
                scope.using.append(
                    (
                        scope.rels[n0:n1],
                        scope.rels[n1:],
                        [_lc(c) for c in t["using_columns"]],
                    )
                )
            return
        alias = _lc(t.get("alias") or "")
        if typ == "BASE_TABLE":
            name = _lc(t.get("table_name", ""))
            if name == self.cat.rates_table and name not in env:
                self.rates_seen = True
            if name in env:
                scope.rels.append(dataclasses.replace(env[name], alias=alias or name))
            elif name in self.cat.tables:
                scope.rels.append(self._base_rel(name, alias or name))
            else:
                scope.rels.append(_Rel(alias or name, None, None, {}))
            return
        if typ == "SUBQUERY":
            sub = (t.get("subquery") or {}).get("node")
            sig = self.node(sub, outer, env)
            if t.get("column_name_alias"):
                sig = _Rel("", None, None, {})
            scope.rels.append(dataclasses.replace(sig, alias=alias))
            return
        scope.rels.append(_Rel(alias, None, None, {}))  # table function, VALUES, PIVOT, ...

    # ----- query nodes -----

    def _ctes(self, n: dict[str, Any], outer: list[_Scope], env: dict[str, _Rel]):
        entries = ((n.get("cte_map") or {}).get("map")) or []
        if not entries:
            return env
        env2 = dict(env)
        for e in entries:
            val = e.get("value") or {}
            sig = self.node(val.get("query_node"), outer, env2)
            if val.get("aliases"):
                sig = _Rel("", None, None, {})
            env2[_lc(e["key"])] = sig
        return env2

    def node(self, n: Any, outer: list[_Scope], env: dict[str, _Rel]) -> _Rel:
        if not isinstance(n, dict):
            raise ValueError("unsupported query node")
        typ = n.get("type")
        env2 = self._ctes(n, outer, env)
        if typ == "SET_OPERATION_NODE":
            kids = n.get("children") or [n.get("left"), n.get("right")]
            sigs = [self.node(k, outer, env2) for k in kids]
            return _Rel("", sigs[0].cols if sigs else None, None, {})
        if typ != "SELECT_NODE":
            raise ValueError(f"unsupported node {typ}")
        scope = _Scope(env=env2)
        st = [scope, *outer]
        conds: list[Any] = []
        self._from(n.get("from_table"), scope, outer, conds, env2)
        items = n.get("select_list") or []
        scope.sel_aliases = {_lc(i["alias"]) for i in items if i.get("alias")}
        where = n.get("where_clause")
        for c in conds:
            self.visit(c, st, pred=True)
        self.visit(where, st, pred=True)
        self.visit(items, st)
        scope.skip_alias = True
        self.visit(n.get("group_expressions"), st)
        self.visit(n.get("having"), st, pred=True)
        self.visit(n.get("qualify"), st, pred=True)
        self.visit(n.get("modifiers"), st)
        scope.skip_alias = False
        try:
            self._fanout(scope, [*conds, where], st)
        except _Unsure:
            pass
        return self._signature(n, scope, st)

    # ----- output signature (columns / key / lineage of a derived relation) -----

    def _signature(self, n: dict[str, Any], scope: _Scope, st: list[_Scope]) -> _Rel:
        outs: list[tuple[str, _Rel | None, str | None]] = []
        complete = True
        for it in n.get("select_list") or []:
            cls = it.get("class")
            alias = _lc(it.get("alias") or "")
            if cls == "STAR":
                if it.get("columns") or it.get("expr"):
                    complete = False
                    continue
                rn = _lc(it.get("relation_name") or "")
                targets = [r for r in scope.rels if not rn or r.alias == rn]
                if rn and not targets:
                    complete = False
                excl = {_lc(x) for x in (it.get("exclude_list") or []) if isinstance(x, str)}
                for r in targets:
                    if r.cols is None:
                        complete = False
                        continue
                    outs += [(c, r, c) for c in sorted(r.cols) if c not in excl]
            elif cls == "COLUMN_REF":
                ref = self.resolve(it["column_names"], st)
                name = alias or _lc(it["column_names"][-1])
                outs.append((name, ref.rel if ref else None, ref.col if ref else None))
            elif alias:
                outs.append((alias, None, None))
        cols = frozenset(o[0] for o in outs) if complete else None
        lineage = {
            name: src.lineage[col]
            for name, src, col in outs
            if src is not None and col is not None and col in src.lineage
        }
        return _Rel("", cols, self._key(n, scope, outs, st), lineage)

    def _key(
        self,
        n: dict[str, Any],
        scope: _Scope,
        outs: list[tuple[str, _Rel | None, str | None]],
        st: list[_Scope],
    ) -> frozenset[str] | None:
        items = n.get("select_list") or []
        nodes = list(fp._walk(items))
        if any(x.get("function_name") in _ROW_CHANGING for x in nodes):
            return None
        has_agg = any(
            x.get("class") == "FUNCTION" and x.get("function_name") in self._agg_names
            for x in nodes
        )

        def names_of(rel: _Rel, col: str) -> str | None:
            for name, src, c in outs:
                if src is rel and c == col:
                    return name
            return None

        gexprs = n.get("group_expressions") or []
        if gexprs or n.get("aggregate_handling") == "FORCE_AGGREGATES":
            gsets = n.get("group_sets") or []
            if gexprs and gsets != [list(range(len(gexprs)))]:
                return None
            picked: list[Any] = []
            if gexprs:
                for g in gexprs:
                    if g.get("class") == "CONSTANT":  # GROUP BY 1
                        try:
                            g = items[int(g["literal"]["text"]) - 1]
                        except (KeyError, ValueError, IndexError, TypeError):
                            return None
                    picked.append(g)
            else:  # GROUP BY ALL: the non-aggregate select items
                picked = [
                    i
                    for i in items
                    if not any(
                        x.get("class") == "FUNCTION" and x.get("function_name") in self._agg_names
                        for x in fp._walk(i)
                    )
                ]
            key: set[str] = set()
            for g in picked:
                if g.get("class") != "COLUMN_REF":
                    return None
                ref = self.resolve(g["column_names"], st)
                nm = names_of(ref.rel, ref.col) if ref else None
                if nm is None:
                    return None
                key.add(nm)
            return frozenset(key)
        if has_agg:
            return frozenset()
        if len(scope.rels) == 1 and (n.get("from_table") or {}).get("type") != "JOIN":
            rel = scope.rels[0]
            if rel.key is None:
                return None
            key = set()
            for k in rel.key:
                nm = names_of(rel, k)
                if nm is None:
                    return None
                key.add(nm)
            return frozenset(key)
        return None

    # ----- column resolution -----

    def resolve(self, names: list[str], st: list[_Scope]) -> _Ref | None:
        names = [_lc(x) for x in names]
        if len(names) == 1:
            col = names[0]
            for i, sc in enumerate(st):
                if i == 0 and sc.skip_alias and col in sc.sel_aliases:
                    return None
                owners = [r for r in sc.rels if r.cols is not None and col in r.cols]
                unknown = any(r.cols is None for r in sc.rels)
                if len(owners) == 1 and not unknown:
                    return _Ref(owners[0], col)
                if owners or unknown:
                    return None
            return None
        qual, col = names[-2], names[-1]
        for sc in st:
            rels = [r for r in sc.rels if r.alias == qual]
            if len(rels) == 1:
                r = rels[0]
                return _Ref(r, col) if (r.cols is None or col in r.cols) else None
            if len(rels) > 1:
                return None
        return None

    # ----- expression walk -----

    def visit(
        self, o: Any, st: list[_Scope], pred: bool = False, sinks: tuple[_Agg, ...] = ()
    ) -> None:
        if isinstance(o, list):
            for x in o:
                self.visit(x, st, pred, sinks)
            return
        if not isinstance(o, dict):
            return
        cls = o.get("class")
        if cls == "COLUMN_REF":
            self._ref(o["column_names"], st, pred, sinks)
            return
        if cls == "SUBQUERY":
            sub = (o.get("subquery") or {}).get("node")
            if sub is not None:
                self.node(sub, st, st[0].env)
            child = o.get("child")
            self.visit(child, st, pred, sinks)
            if pred and isinstance(child, dict):
                self._currency_operand(child, st)
            return
        if cls == "CASE":
            for chk in o.get("case_checks") or []:
                self.visit(chk.get("when_expr"), st, True, sinks)
                self.visit(chk.get("then_expr"), st, pred, sinks)
            self.visit(o.get("else_expr"), st, pred, sinks)
            self.visit(o.get("case_expr"), st, pred, sinks)
            return
        if cls == "FUNCTION":
            self.visit(o.get("filter"), st, True, sinks)
            name = o.get("function_name")
            args = o.get("arguments") or []
            if name in AGG_FUNCS and not o.get("distinct") and args and not o.get("is_operator"):
                agg = _Agg(name)
                self.visit(args, st, False, (agg,))
                st[0].aggs.append(agg)
                self.aggs.append(agg)
                for k, v in o.items():
                    if k not in ("arguments", "filter"):
                        self.visit(v, st, pred, sinks)
                return
            for k, v in o.items():
                if k != "filter":
                    self.visit(v, st, pred, sinks)
            return
        if pred and o.get("type") in ("COMPARE_EQUAL", "COMPARE_IN"):
            kids = [o.get("left"), o.get("right")] if o["type"] == "COMPARE_EQUAL" else None
            if kids is None:
                c = o.get("children") or []
                kids = c[:1]
            for kid in kids:
                if isinstance(kid, dict):
                    self._currency_operand(kid, st)
        for v in o.values():
            if isinstance(v, dict | list):
                self.visit(v, st, pred, sinks)

    def _currency_operand(self, e: dict[str, Any], st: list[_Scope]) -> None:
        cc = self.cat.currency_col
        if cc is None or e.get("class") != "COLUMN_REF":
            return
        ref = self.resolve(e["column_names"], st)
        if ref is not None:
            if ref.qual == cc:
                self.currency_eq = True
        elif _lc(e["column_names"][-1]) == cc.split(".")[-1]:
            self.currency_eq = True  # unresolved but named like the currency column: unsure

    def _ref(self, names: list[str], st: list[_Scope], pred: bool, sinks: tuple[_Agg, ...]) -> None:
        r = self.resolve(names, st)
        if r is None:
            for s in sinks:
                s.unsure = True
            if pred:
                self.pred_unresolved.add(_lc(names[-1]))
            return
        for s in sinks:
            s.refs.append(r)
        q = r.qual
        if q:
            if q in self.cat.deprecated:
                self.dep.add(q)
            if pred:
                self.pred_cols.add(q)

    def refs_in(self, e: Any, st: list[_Scope]) -> tuple[list[_Ref], bool]:
        """Resolved column references of an expression (no subqueries); bad = some unresolved."""
        refs: list[_Ref] = []
        bad = False

        def go(o: Any) -> None:
            nonlocal bad
            if isinstance(o, list):
                for x in o:
                    go(x)
            elif isinstance(o, dict):
                if o.get("class") == "COLUMN_REF":
                    r = self.resolve(o["column_names"], st)
                    if r is None:
                        bad = True
                    else:
                        refs.append(r)
                elif o.get("class") == "SUBQUERY":
                    go(o.get("child"))
                else:
                    for v in o.values():
                        if isinstance(v, dict | list):
                            go(v)

        go(e)
        return refs, bad

    # ----- fanout -----

    def _fanout(self, scope: _Scope, preds: list[Any], st: list[_Scope]) -> None:
        rels = scope.rels
        if scope.unsure or len(rels) < 2 or not scope.aggs:
            return
        if any(r.key is None for r in rels):
            return
        if len({r.alias for r in rels}) != len(rels):
            return
        idx = {id(r): i for i, r in enumerate(rels)}
        conj = [c for p in preds for c in _conjuncts(p)]
        entries: dict[int, list[tuple[str, frozenset[int]]]] = {}
        for e in conj:
            if e.get("type") != "COMPARE_EQUAL":
                continue
            for a, b in ((e.get("left"), e.get("right")), (e.get("right"), e.get("left"))):
                if not isinstance(a, dict) or a.get("class") != "COLUMN_REF":
                    continue
                ra = self.resolve(a["column_names"], st)
                if ra is None:
                    raise _Unsure
                if id(ra.rel) not in idx:
                    continue
                refs, bad = self.refs_in(b, st)
                if bad:
                    raise _Unsure
                src = frozenset(idx[id(r.rel)] for r in refs if id(r.rel) in idx)
                if idx[id(ra.rel)] in src:
                    continue
                entries.setdefault(idx[id(ra.rel)], []).append((ra.col, src))
        for left, right, cols in scope.using:
            for c in cols:
                for tgt, other in ((right, left), (left, right)):
                    owners = {idx[id(r)] for r in other if r.cols is not None and c in r.cols}
                    if any(r.cols is None for r in other):
                        raise _Unsure
                    for r in tgt:
                        if r.cols is not None and c in r.cols:
                            entries.setdefault(idx[id(r)], []).append((c, frozenset(owners)))
        asof_refs: set[tuple[int, str]] = set()
        for p in preds:
            refs, _ = self.refs_in(p, st)
            asof_refs |= {(idx[id(r.rel)], r.col) for r in refs if id(r.rel) in idx}
        edges: dict[int, set[int]] = {i: set() for i in range(len(rels))}
        everyone = set(range(len(rels)))
        for b, rel in enumerate(rels):
            ents = entries.get(b, [])
            covered = {c for c, _ in ents}
            assert rel.key is not None
            ok = rel.key <= covered
            if not ok and rel.table in self.cat.scd:
                kcols, vf, vt = self.cat.scd[rel.table]
                ok = kcols <= covered and (b, vf) in asof_refs and (b, vt) in asof_refs
            if not ok:
                continue
            srcs = set().union(*(s for _, s in ents)) if ents else set()
            for r in (srcs or everyone) - {b}:
                edges[r].add(b)

        def reach(i: int) -> set[int]:
            seen = {i}
            todo = [i]
            while todo:
                for j in edges[todo.pop()]:
                    if j not in seen:
                        seen.add(j)
                        todo.append(j)
            return seen

        reaches = {i: reach(i) for i in range(len(rels))}
        preserved = {i for i, r in reaches.items() if len(r) == len(rels)}
        for agg in scope.aggs:
            arg = sorted({idx[id(r.rel)] for r in agg.refs if id(r.rel) in idx})
            if agg.unsure or not arg or preserved & set(arg):
                continue
            best = min(arg, key=lambda i: len(rels) - len(reaches[i]))
            missed = [rels[j].label() for j in sorted(set(range(len(rels))) - reaches[best])]
            cols = sorted({f"{r.rel.label()}.{r.col}" for r in agg.refs if id(r.rel) in idx})
            scd_missing = [
                rels[j].label()
                for j in sorted(set(range(len(rels))) - reaches[best])
                if rels[j].table in self.cat.scd
            ]
            hint = (
                "Aggregate the many-side in a subquery or CTE grouped by the join key before "
                "joining, or aggregate from the table whose grain you are measuring."
            )
            if scd_missing:
                hint += (
                    f" For history table(s) {', '.join(scd_missing)}, also restrict to the "
                    "interval that covers the event time (valid_from <= ts < valid_to)."
                )
            self.fanout.append(
                Check(
                    "fanout",
                    f"{agg.fn}({', '.join(cols)}) may be inflated: it is joined to "
                    f"{', '.join(missed)}, which can match several rows per "
                    f"{rels[best].label()} row.",
                    hint,
                    {
                        "aggregate": agg.fn,
                        "columns": cols,
                        "joined_at_finer_grain": missed,
                    },
                )
            )

    # ----- results -----

    def results(self) -> list[Check]:
        cat = self.cat
        out: list[Check] = list(self.fanout)
        for column, measures, desc in cat.rules:
            col_name = column.split(".")[-1]
            if column in self.pred_cols or col_name in self.pred_unresolved:
                continue
            hit = sorted({q for a in self.aggs for r in a.refs if (q := r.qual) in measures})
            if hit:
                out.append(
                    Check(
                        "required_filter",
                        f"Aggregates {', '.join(hit)} but nothing in the query filters on "
                        f"{column}: {desc}",
                        f"Add a predicate on {column} (WHERE, JOIN ... ON or HAVING).",
                        {"column": column, "measures": hit, "rule": desc},
                    )
                )
        if cat.money_cols and not (
            self.rates_seen
            or self.currency_eq
            or (cat.currency_col or "").split(".")[-1] in self.pred_unresolved
        ):
            hit = sorted(
                {
                    q
                    for a in self.aggs
                    if a.fn in ("sum", "avg")
                    for r in a.refs
                    if (q := r.qual) in cat.money_cols
                }
            )
            if hit:
                out.append(
                    Check(
                        "currency_mix",
                        f"Sums or averages {', '.join(hit)} in local currency without "
                        "converting or restricting to one currency.",
                        f"Join {cat.rates_table} to convert to a single currency, or filter "
                        f"on {cat.currency_col}.",
                        {
                            "columns": hit,
                            "currency_column": cat.currency_col,
                            "rates_table": cat.rates_table,
                        },
                    )
                )
        for q in sorted(self.dep):
            repl = cat.deprecated[q]
            out.append(
                Check(
                    "deprecated_column",
                    f"{q} is deprecated.",
                    f"Use {repl} instead of {q}.",
                    {"column": q, "replacement": repl},
                )
            )
        seen: set[tuple[str, str]] = set()
        uniq = []
        for c in sorted(out, key=lambda c: (c.check, c.message)):
            if (c.check, c.message) not in seen:
                seen.add((c.check, c.message))
                uniq.append(c)
        return uniq


class _Unsure(Exception):
    """Internal: the scope cannot be analysed with confidence (stay silent)."""


def check_sql(sql: str, catalog: Catalog) -> list[Check]:
    """Advisory checks for one SELECT. Never raises; unparseable or unclear SQL gives []."""
    hit = catalog._memo.get(sql)
    if hit is not None:
        return list(hit)
    try:
        stmts = fp.parse(sql)
        if len(stmts) != 1:
            return []
        stmt = fp._strip_and_lower(stmts[0])
        a = _Analyzer(catalog)
        a.node(stmt.get("node"), [], {})
        res = a.results()
    except Exception:  # noqa: BLE001 - guards are advisory and must never fail a query
        return []
    if len(catalog._memo) >= _MEMO_MAX:
        catalog._memo.clear()
    catalog._memo[sql] = tuple(res)
    return res
