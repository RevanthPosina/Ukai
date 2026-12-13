"""Per-query scorecard and lint warnings (Phase 3). Pure functions plus a row-count cache.

The scorecard is a deterministic function of facts the engine already has. It never contains
a correctness signal. Contract: docs/history/phase3_plan.md and the Phase 3 section of DECISIONS.md.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any

from ukaidb.backend.base import Backend, BackendSQLError, Plan
from ukaidb.engine.fingerprint import QueryFeatures, query_features

LARGE_TABLE_ROWS = 1_000_000
COST_LOW_BELOW = 0.10
COST_MEDIUM_BELOW = 0.50

WARNING_HINTS = {
    "full_scan_large_table": "Add a WHERE filter (time range or key) on the large table.",
    "cross_join": "Add a join condition; a join without one multiplies the row counts.",
    "select_star": "Select only the columns you need, or add a LIMIT.",
    "repeated_query": "You already ran this exact query; reuse the earlier result.",
    "truncated_result": "Only part of the rows is shown; do not infer totals from them.",
}


class TableRowCounts:
    """Row counts per table, cached by snapshot id (a changed table has a new snapshot id)."""

    def __init__(self, backend: Backend) -> None:
        self._backend = backend
        self._cache: dict[tuple[str, str], int] = {}
        self._mu = threading.Lock()

    def counts(self, snapshots: Mapping[str, str], pool_id: str | None) -> dict[str, int]:
        out: dict[str, int] = {}
        for table, snap in snapshots.items():
            key = (table, snap)
            with self._mu:
                n = self._cache.get(key)
            if n is None:
                try:
                    n = self._backend.table_rows(table, pool_id)
                except (KeyError, BackendSQLError):
                    continue  # unknown here: simply not counted
                with self._mu:
                    self._cache[key] = n
            out[table] = n
        return out


def lint(
    features: QueryFeatures,
    plan: Plan | None,
    table_rows: Mapping[str, int],
    repeated: bool,
) -> list[str]:
    """Warning codes, in a fixed order. `table_rows` covers the referenced tables."""
    large = any(n >= LARGE_TABLE_ROWS for n in table_rows.values())
    out: list[str] = []
    aggregated = plan is not None and any(
        "AGGREGATE" in op or "GROUP_BY" in op for op in plan.operators
    )
    # raw-row read of a large table: aggregates over the whole table are legitimate
    if large and not features.has_where and not features.has_limit and not aggregated:
        out.append("full_scan_large_table")
    # single-row sides (scalar subqueries, several COUNT(DISTINCT)s) are combined with cheap
    # cross products by DuckDB; only a product of two multi-row inputs is a real cross join
    if plan is not None and any(min(a, b) > 1 for a, b in plan.cross_products):
        out.append("cross_join")
    if large and features.select_star and not features.has_limit:
        out.append("select_star")
    if repeated:
        out.append("repeated_query")
    return out


def cost_rank(rows_scanned: int, table_rows: Mapping[str, int]) -> str:
    total = sum(table_rows.values())
    if rows_scanned <= 0:
        return "low"
    if total <= 0:
        return "high"
    frac = rows_scanned / total
    return "low" if frac < COST_LOW_BELOW else "medium" if frac < COST_MEDIUM_BELOW else "high"


def build_scorecard(
    *,
    sql: str,
    served_from: str,  # fresh | cache | dedup
    actual_scan_rows: int | None,
    plan: Plan | None,
    result_rows: int,
    max_scan_rows: int | None,
    table_rows: Mapping[str, int],
    repeated: bool,
) -> dict[str, Any]:
    reused = served_from != "fresh"
    if reused:
        scanned = 0
    else:
        scanned = actual_scan_rows if actual_scan_rows is not None else 0
    pct = 100.0 * scanned / max_scan_rows if max_scan_rows else None
    return {
        "served_from": served_from,
        "rows_scanned": scanned,
        "est_rows": plan.est_rows if plan is not None else None,
        "budget_used_pct": pct,
        "result_rows": result_rows,
        "warnings": lint(query_features(sql), plan, table_rows, repeated),
        "cost_rank": cost_rank(scanned, table_rows),
    }
