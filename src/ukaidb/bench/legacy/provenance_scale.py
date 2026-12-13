"""Provenance scale: how long does the graph take to build, and what does a traversal cost?

Real benchmark run directories hold a query_log.jsonl per condition and seed but no
events.jsonl (they predate the event log), so each graph is built from the query log alone.
Per directory this times:

  build    Provenance(...) from the parsed log rows, repeated --repeats times
  lineage  one call per query row (every query in the log)
  impact   one call per query row: impact_of_snapshots() over the snapshots that query read,
           i.e. "what would be stale if this snapshot set were superseded", the same traversal
           impact(event_id) runs

Each timing is measured with perf_counter on this machine; nothing is estimated.

    python -m ukaidb.bench.legacy.provenance_scale --runs data/runs/X data/runs/Y
"""

from __future__ import annotations

import argparse
import math
import statistics
import sys
import time
from pathlib import Path

from ukaidb.engine.events import read_jsonl
from ukaidb.engine.provenance import Provenance


def _p99(xs: list[float]) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, math.ceil(0.99 * len(s)) - 1)]


def log_dirs(runs: list[str]) -> list[tuple[str, str, Path]]:
    """(run name, label, dir containing query_log.jsonl) for every condition/seed dir."""
    out = []
    for r in runs:
        root = Path(r)
        for log in sorted(root.glob("*/seed*/query_log.jsonl")) or sorted(
            root.glob("**/query_log.jsonl")
        ):
            out.append((root.name, "/".join(log.parent.relative_to(root).parts), log.parent))
    return out


def measure(d: Path, repeats: int) -> dict[str, float | int]:
    rows = read_jsonl(d / "query_log.jsonl")
    events = read_jsonl(d / "events.jsonl")  # absent in the benchmark runs
    builds = []
    g = None
    for _ in range(max(repeats, 1)):
        t0 = time.perf_counter()
        g = Provenance(rows, events)
        builds.append((time.perf_counter() - t0) * 1000.0)
    assert g is not None
    lin, imp = [], []
    for qid in g.query_ids():
        t0 = time.perf_counter()
        g.lineage(qid)
        lin.append((time.perf_counter() - t0) * 1000.0)
        snaps = list(g.lineage(qid)["snapshots"].values())
        t0 = time.perf_counter()
        g.impact_of_snapshots(snaps)
        imp.append((time.perf_counter() - t0) * 1000.0)
    return {
        "rows": len(rows),
        "events": len(events),
        "nodes": len(g.node_set()),
        "edges": len(g.edge_set()),
        "build_med": statistics.median(builds),
        "build_max": max(builds),
        "lin_med": statistics.median(lin) if lin else 0.0,
        "lin_p99": _p99(lin) if lin else 0.0,
        "imp_med": statistics.median(imp) if imp else 0.0,
        "imp_p99": _p99(imp) if imp else 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ukaidb.bench.legacy.provenance_scale")
    ap.add_argument("--runs", nargs="+", required=True, metavar="DIR")
    ap.add_argument("--repeats", type=int, default=5, help="graph builds timed per log")
    args = ap.parse_args(argv)
    dirs = log_dirs(args.runs)
    if not dirs:
        print("error: no query_log.jsonl found under the given runs", file=sys.stderr)
        return 1
    print(
        "| run | condition/seed | log rows | nodes | edges | build med ms | build max ms "
        "| lineage med ms | lineage p99 ms | impact med ms | impact p99 ms |"
    )
    print("|" + "---|" * 11)
    tot_rows = 0
    for run, label, d in dirs:
        m = measure(d, args.repeats)
        tot_rows += int(m["rows"])
        print(
            f"| {run} | {label} | {m['rows']} | {m['nodes']} | {m['edges']} "
            f"| {m['build_med']:.1f} | {m['build_max']:.1f} "
            f"| {m['lin_med']:.4f} | {m['lin_p99']:.4f} "
            f"| {m['imp_med']:.4f} | {m['imp_p99']:.4f} |"
        )
    print(f"\n{len(dirs)} logs, {tot_rows} query rows; built from the query log alone (no events).")
    print(f"command: python -m ukaidb.bench.legacy.provenance_scale {' '.join(sys.argv[1:])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
