"""Per-shape / per-agent / per-task summary of the query log (Phase 8C, adapted from
pg_stat_statements). A pure function of the log rows: nothing is stored, so it is identical
after a rebuild from the log. Contract: docs/DECISIONS.md "Phase 8 contracts"."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any

BY = {"shape": "fp_shape", "agent": "agent_id", "task": "task_id"}
OUTCOMES = ("executed", "cache_hit", "derived", "deduped", "rejected", "killed", "error")
NO_KEY = "(none)"


def _pct(sorted_vals: list[float], p: float) -> float | None:
    """Nearest-rank percentile of an ascending list."""
    if not sorted_vals:
        return None
    return sorted_vals[max(math.ceil(p * len(sorted_vals)) - 1, 0)]


def _root(r: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """The executed query a reused row was served from (following replay_of / served_from)."""
    seen: set[str] = set()
    while r.get("outcome") != "executed":
        nxt = r.get("replay_of") or r.get("served_from")
        if nxt is None or nxt in seen or nxt not in by_id:
            return None
        seen.add(nxt)
        r = by_id[nxt]
    return r


def query_stats(
    rows: Iterable[dict[str, Any]], by: str = "shape", since: float | None = None
) -> list[dict[str, Any]]:
    """One dict per key (shape hash, agent or task), sorted by calls descending.

    replay: rows with replay_of set (not also counted under their outcome).
    rows_scanned: sum of actual_scan_rows.
    rows_saved: over reused rows (cache_hit, derived, deduped, replay), the actual_scan_rows of
    the executed query found by following served_from / replay_of to the root."""
    if by not in BY:
        raise ValueError(f"by must be one of {sorted(BY)}, got {by!r}")
    col = BY[by]
    log = list(rows)
    by_id = {r["query_id"]: r for r in log if r.get("query_id")}
    groups: dict[str, dict[str, Any]] = {}
    durations: dict[str, list[float]] = {}
    agents: dict[str, set[str]] = {}
    for r in log:
        if since is not None and (r.get("ts") or 0.0) < since:
            continue
        key = r.get(col)
        key = NO_KEY if key is None else str(key)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                "key": key,
                "calls": 0,
                **{o: 0 for o in OUTCOMES},
                "replay": 0,
                "agents": 0,
                "rows_scanned": 0,
                "rows_saved": 0,
                "p50_ms": None,
                "p95_ms": None,
                "example_sql": r.get("sql"),
            }
            durations[key], agents[key] = [], set()
        g["calls"] += 1
        outcome = r.get("outcome")
        replay = bool(r.get("replay_of"))
        if replay:
            g["replay"] += 1
        elif outcome in OUTCOMES:
            g[outcome] += 1
        agents[key].add(r.get("agent_id"))
        g["rows_scanned"] += r.get("actual_scan_rows") or 0
        if r.get("duration_ms") is not None:
            durations[key].append(float(r["duration_ms"]))
        if replay or outcome in ("cache_hit", "derived", "deduped"):
            root = _root(r, by_id)
            if root is not None:
                g["rows_saved"] += root.get("actual_scan_rows") or 0
    for key, g in groups.items():
        d = sorted(durations[key])
        g["agents"] = len(agents[key])
        g["p50_ms"], g["p95_ms"] = _pct(d, 0.50), _pct(d, 0.95)
    return sorted(groups.values(), key=lambda g: -g["calls"])  # stable: first seen wins ties
