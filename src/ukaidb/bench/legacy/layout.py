"""Phase 4b: does a sorted layout help the agent workload? Offline, no LLM calls.

Builds data/layout_sorted.duckdb: the same tables, with taxi rewritten in pickup_at order
so DuckDB's per-row-group min/max (zonemaps) can skip data on time filters. Then re-runs
every distinct successful SQL from the given runs' condition A logs on both databases and
compares wall time (median of N repeats, after one warm-up each).

"Scan rows" in our logs are rows after pushed-down filters, so they cannot show pruning;
wall time is the measure here. Bench code may use duckdb directly.

    python -m ukaidb.bench.legacy.layout --runs data/runs/X data/runs/Y [--repeats 5]
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from pathlib import Path

import duckdb

SRC = Path("data/real.duckdb")
SORTED = Path("data/layout_sorted.duckdb")


def build_sorted(src: Path = SRC, dst: Path = SORTED) -> None:
    if dst.exists():
        return
    con = duckdb.connect(str(dst))
    try:
        con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
        con.execute("CREATE TABLE taxi AS SELECT * FROM src.taxi ORDER BY pickup_at")
        con.execute("CREATE TABLE hits AS SELECT * FROM src.hits ORDER BY eventtime")
        con.execute("DETACH src")
    finally:
        con.close()


def logged_sql(runs: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for run in runs:
        for log in sorted(Path(run).glob("A/seed*/query_log.jsonl")):
            for line in log.read_text().splitlines():
                r = json.loads(line)
                if r.get("outcome") == "executed" and r.get("sql"):
                    seen.setdefault(r["sql"], None)
    return list(seen)


def time_sql(con, sql: str, repeats: int) -> float | None:
    try:
        con.execute(sql).fetchall()  # warm-up
        ts = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            con.execute(sql).fetchall()
            ts.append((time.perf_counter() - t0) * 1000)
        return statistics.median(ts)
    except duckdb.Error:
        return None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--runs", nargs="+", required=True)
    p.add_argument("--repeats", type=int, default=5)
    p.add_argument("--db", default=str(SRC), help="unsorted source database")
    a = p.parse_args(argv)
    src = Path(a.db)
    build_sorted(src)
    sqls = logged_sql(a.runs)
    base = duckdb.connect(str(src), read_only=True)
    srt = duckdb.connect(str(SORTED), read_only=True)
    pairs = []
    for q in sqls:
        tb, ts = time_sql(base, q, a.repeats), time_sql(srt, q, a.repeats)
        if tb is not None and ts is not None:
            pairs.append((tb, ts, "pickup_at" in q.lower() and "where" in q.lower()))
    base.close()
    srt.close()

    def summary(rows):
        if not rows:
            return "n=0"
        tb = sum(r[0] for r in rows)
        ts = sum(r[1] for r in rows)
        ratios = sorted(r[1] / r[0] for r in rows if r[0] > 0)
        med = statistics.median(ratios)
        return (
            f"n={len(rows)} total {tb:.0f} ms -> {ts:.0f} ms ({100 * (ts / tb - 1):+.1f}%), "
            f"median per-query ratio {med:.2f}"
        )

    print(f"queries timed: {len(pairs)} of {len(sqls)} distinct; repeats={a.repeats}")
    print("all:                  ", summary(pairs))
    print("time-filtered (taxi): ", summary([r for r in pairs if r[2]]))
    print("other:                ", summary([r for r in pairs if not r[2]]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
