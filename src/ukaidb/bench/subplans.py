"""Sub-plan redundancy: how much of the physical work agents ask for repeats, measured on
plan subtrees rather than identical SQL.

For each query in a run's query logs, take `EXPLAIN (FORMAT JSON)` and hash every subtree of
the physical plan bottom-up (operator name, extra_info without the estimated cardinality,
ordered child hashes). Two queries that share a filtered scan but differ above it share the
scan hash and nothing else. The bench may use duckdb directly (only engine/agent code may not).
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import duckdb

_IGNORED = {"Estimated Cardinality"}

METRICS = [
    ("subplans_total", "sub-plans (total)"),
    ("subplans_distinct", "sub-plans (distinct)"),
    ("duplicate_pct", "sub-plan duplicate %"),
    ("leaf_duplicate_pct", "leaf sub-plan duplicate %"),
    ("inner_duplicate_pct", "size>=2 sub-plan duplicate %"),
    ("cross_attempt_shared_pct", "cross-attempt shared %"),
    ("cross_task_shared_pct", "cross-task shared %"),
    ("queries_analyzed", "queries analyzed"),
    ("queries_unexplainable", "queries unexplainable"),
]


# ---------- pure plan hashing ----------


def _hash_node(node: dict, out: list[tuple[str, int]]) -> tuple[str, int]:
    child_hashes: list[str] = []
    size = 1
    for child in node.get("children") or []:
        h, n = _hash_node(child, out)
        child_hashes.append(h)
        size += n
    extra = node.get("extra_info")
    info = (
        {k: v for k, v in extra.items() if k not in _IGNORED}
        if isinstance(extra, dict)
        else extra  # older/other formats: a plain string
    )
    payload = json.dumps(
        [node.get("name", ""), info, child_hashes], sort_keys=True, separators=(",", ":")
    )
    h = hashlib.sha1(payload.encode()).hexdigest()
    out.append((h, size))
    return h, size


def plan_hashes(plan: Any) -> list[tuple[str, int]]:
    """Parsed EXPLAIN JSON (a root node or a list of roots) -> [(hash, subtree size)] for every
    subtree, children before parents."""
    roots = plan if isinstance(plan, list) else [plan]
    out: list[tuple[str, int]] = []
    for root in roots:
        if isinstance(root, dict):
            _hash_node(root, out)
    return out


def explain_plan(con: Any, sql: str) -> Any | None:
    """Physical plan as parsed JSON, or None if the statement cannot be explained."""
    try:
        rows = con.execute("EXPLAIN (FORMAT JSON) " + sql).fetchall()
        return json.loads(rows[0][1])
    except Exception:
        return None


# ---------- metrics ----------


def _pct_dup(total: int, distinct: int) -> float | None:
    return 100.0 * (1 - distinct / total) if total else None


def compute_metrics(
    items: list[tuple[str | None, str | None, list[tuple[str, int]]]], unexplainable: int = 0
) -> dict[str, Any]:
    """items: one (task_id, agent_id, [(hash, size), ...]) per analyzed query."""
    all_h: list[str] = []
    leaf_h: list[str] = []
    inner_h: list[str] = []
    agents_by_task_hash: dict[tuple[str, str], set[str | None]] = defaultdict(set)
    tasks_by_hash: dict[str, set[str]] = defaultdict(set)
    for task_id, agent_id, hashes in items:
        for h, size in hashes:
            all_h.append(h)
            (leaf_h if size == 1 else inner_h).append(h)
            if task_id is not None:
                agents_by_task_hash[(task_id, h)].add(agent_id)
                tasks_by_hash[h].add(task_id)
    pairs = len(agents_by_task_hash)
    cross_attempt = sum(len(a) >= 2 for a in agents_by_task_hash.values())
    return {
        "subplans_total": len(all_h),
        "subplans_distinct": len(set(all_h)),
        "duplicate_pct": _pct_dup(len(all_h), len(set(all_h))),
        "leaf_duplicate_pct": _pct_dup(len(leaf_h), len(set(leaf_h))),
        "inner_duplicate_pct": _pct_dup(len(inner_h), len(set(inner_h))),
        "cross_attempt_shared_pct": 100.0 * cross_attempt / pairs if pairs else None,
        "cross_task_shared_pct": (
            100.0 * sum(len(t) >= 2 for t in tasks_by_hash.values()) / len(tasks_by_hash)
            if tasks_by_hash
            else None
        ),
        "queries_analyzed": len(items),
        "queries_unexplainable": unexplainable,
    }


def seed_subplan_metrics(log_path: Path, con: Any) -> dict[str, Any]:
    plans: dict[str, Any] = {}  # sql -> hashes, or None if unexplainable
    items: list[tuple[str | None, str | None, list[tuple[str, int]]]] = []
    bad = 0
    for line in log_path.read_text().splitlines() if log_path.exists() else []:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("fp_exact") is None or not row.get("sql"):
            continue  # parse failure
        sql = row["sql"]
        if sql not in plans:
            plan = explain_plan(con, sql)
            plans[sql] = None if plan is None else plan_hashes(plan)
        if plans[sql] is None:
            bad += 1
        else:
            items.append((row.get("task_id"), row.get("agent_id"), plans[sql]))
    return compute_metrics(items, bad)


def analyze_run(run_dir: str | Path, db: str | Path) -> dict[str, Any]:
    run_dir = Path(run_dir)
    meta_path = run_dir / "meta.json"
    if meta_path.exists():
        conds = json.loads(meta_path.read_text()).get("conditions", [])
    else:
        conds = sorted(p.name for p in run_dir.iterdir() if p.is_dir())
    con = duckdb.connect(str(db), read_only=True)
    out: dict[str, Any] = {"run_dir": str(run_dir), "conditions": {}}
    try:
        for cond in conds:
            dirs = sorted((run_dir / cond).glob("seed*"), key=lambda p: int(p.name[4:]))
            per_seed = [seed_subplan_metrics(d / "query_log.jsonl", con) for d in dirs]
            if not per_seed:
                continue
            mean: dict[str, float | None] = {}
            for key, _ in METRICS:
                vals = [s[key] for s in per_seed if s[key] is not None]
                mean[key] = sum(vals) / len(vals) if vals else None
            out["conditions"][cond] = {"seeds": len(per_seed), "mean": mean, "per_seed": per_seed}
    finally:
        con.close()
    return out


def format_table(result: dict[str, Any]) -> str:
    conds = result["conditions"]
    names = list(conds)
    lines = [
        f"# Sub-plan redundancy {Path(result['run_dir']).name}",
        "",
        "Mean across seeds; " + ", ".join(f"{c}: {conds[c]['seeds']} seeds" for c in names) + ".",
        "",
        "| metric | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for key, label in METRICS:
        cells = []
        for c in names:
            v = conds[c]["mean"][key]
            cells.append("n/a" if v is None else f"{v:.1f}")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
