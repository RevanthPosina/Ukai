"""BranchBench-style microbenchmark of pinned pools on DuckLake (Phase 5).

    python -m ukaidb.bench.legacy.branchbench --root data/lake_bench \
        --source data/real.duckdb [--quick]

Loads the taxi table from --source into a fresh DuckLake at --root and times pool operations
through the AgentEngine API (cache disabled, so every read executes). REAL data, REAL timings:
nothing here is simulated or tuned. Latencies are wall-clock medians on this machine.
Rows are selected for delete/update with `rowid` ranges so that each nesting level touches
disjoint base rows. --quick uses the first 1M taxi rows and fewer repetitions.
"""

from __future__ import annotations

import argparse
import shutil
import statistics
import tempfile
import time
from pathlib import Path

import pyarrow as pa

from ukaidb.backend.base import Backend
from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.engine.api import AgentEngine

QUERY = "SELECT pu_location_id, count(*), sum(total_amount) FROM taxi GROUP BY 1"
CHUNK = 1000


def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000.0


def _median(xs: list[float]) -> float:
    return statistics.median(xs)


def parquet_bytes(root: Path) -> tuple[int, int]:
    files = [p for p in (root / "files").rglob("*.parquet")]
    return sum(p.stat().st_size for p in files), len(files)


def load_source(source: str, limit: int | None) -> pa.Table:
    b: Backend = DuckDBBackend(source)
    try:
        b.open_session("src")
        sql = "SELECT * FROM taxi" + (f" LIMIT {limit}" if limit else "")
        return b.execute("src", sql).table
    finally:
        b.close()


def _writer(e: AgentEngine, pool: str, agent: str = "bench"):
    return e.session(agent, role="writer", pool_id=pool)


def _rows(lo: int) -> str:
    return f"rowid BETWEEN {lo} AND {lo + CHUNK - 1}"


def _read_ms(e: AgentEngine, pool: str | None, reps: int) -> float:
    s = e.session("reader", pool_id=pool)
    try:
        e.run(s, QUERY)  # warm-up (file cache, plan), not counted
        out = []
        for _ in range(reps):
            t0 = time.perf_counter()
            e.run(s, QUERY)
            out.append(_ms(t0))
        return _median(out)
    finally:
        e.close_session(s)


def _fmt(x: float) -> str:
    return f"{x:,.1f}" if x < 1000 else f"{x:,.0f}"


def run(root: Path, source: str, quick: bool) -> list[tuple[str, str, str]]:
    if root.exists():
        if not (root / "meta.ducklake").exists() and any(root.iterdir()):
            raise SystemExit(f"{root} exists and is not a DuckLake created by this benchmark")
        shutil.rmtree(root)
    reps_create = 5 if quick else 20
    reps_read = 3 if quick else 5
    depths = [1, 2, 4] if quick else [1, 2, 4, 8]
    live_counts = [1, 10] if quick else [1, 10, 100]
    rows: list[tuple[str, str, str]] = []

    data = load_source(source, 1_000_000 if quick else None)
    n = data.num_rows
    state = Path(tempfile.mkdtemp(prefix="branchbench-"))
    e = AgentEngine(DuckLakeBackend(root), state_dir=state, cache_enabled=False)
    try:
        t0 = time.perf_counter()
        e.load_table("taxi", data)
        rows.append(("load taxi into DuckLake", _fmt(_ms(t0)) + " ms", f"{n:,} rows"))
        spare = data.slice(0, CHUNK)  # rows to append
        del data

        # 1. create / discard latency
        cs, ds = [], []
        for _ in range(reps_create):
            t0 = time.perf_counter()
            p = e.create_pool("bench")
            cs.append(_ms(t0))
            t0 = time.perf_counter()
            e.discard_pool(p)
            ds.append(_ms(t0))
        rows.append(
            (
                "create_pool (root, metadata-only)",
                _fmt(_median(cs)) + " ms",
                f"median of {reps_create}",
            )
        )
        rows.append(("discard_pool", _fmt(_median(ds)) + " ms", f"median of {reps_create}"))

        # 2. storage: parquet bytes before / after creating 10 pools
        before, nfiles0 = parquet_bytes(root)
        made = [e.create_pool("bytes") for _ in range(10)]
        after, nfiles1 = parquet_bytes(root)
        rows.append(
            (
                "parquet bytes before / after 10 create_pool",
                f"{before:,} / {after:,}",
                f"files {nfiles0} -> {nfiles1}",
            )
        )
        for p in made:
            e.discard_pool(p)

        # 3. read latency vs nesting depth (each level deletes and appends 1,000 rows)
        rows.append(
            ("read: main", _fmt(_read_ms(e, None, reps_read)) + " ms", f"median of {reps_read}")
        )
        parent = None
        chain: dict[int, str] = {}
        for depth in range(1, max(depths) + 1):
            p = e.create_pool(f"d{depth}", parent=parent)
            w = _writer(e, p)
            e.pool_delete(w, "taxi", _rows(10_000 * depth))
            e.pool_write(w, "taxi", spare)
            chain[depth] = parent = p
        for depth in depths:
            rows.append(
                (
                    f"read: nested depth {depth}",
                    _fmt(_read_ms(e, chain[depth], reps_read)) + " ms",
                    f"median of {reps_read}",
                )
            )
        for p in reversed(list(chain.values())):
            e.discard_pool(p)

        # 4. read latency vs number of live pools (each pool: delete + append 1,000 rows)
        live: list[str] = []
        for target in live_counts:
            while len(live) < target:
                p = e.create_pool("live")
                w = _writer(e, p)
                e.pool_delete(w, "taxi", _rows(20_000 + CHUNK * len(live)))
                e.pool_write(w, "taxi", spare)
                live.append(p)
            rows.append(
                (
                    f"read: main with {target} live pools",
                    _fmt(_read_ms(e, None, reps_read)) + " ms",
                    f"median of {reps_read}",
                )
            )
            rows.append(
                (
                    f"read: pool #1 with {target} live pools",
                    _fmt(_read_ms(e, live[0], reps_read)) + " ms",
                    f"median of {reps_read}",
                )
            )
        for p in live:
            e.discard_pool(p)

        # 5. write cost of 1,000 rows (fresh pool each repetition)
        ops: dict[str, list[float]] = {"delete": [], "update": [], "append": []}
        for i in range(reps_read):
            p = e.create_pool("w")
            w = _writer(e, p)
            lo = 500_000 + 10_000 * i
            t0 = time.perf_counter()
            got = e.pool_delete(w, "taxi", _rows(lo))
            ops["delete"].append(_ms(t0))
            assert got == CHUNK, got
            t0 = time.perf_counter()
            got = e.pool_update(w, "taxi", "total_amount = total_amount + 1", _rows(lo + 5_000))
            ops["update"].append(_ms(t0))
            assert got == CHUNK, got
            t0 = time.perf_counter()
            e.pool_write(w, "taxi", spare)
            ops["append"].append(_ms(t0))
            e.discard_pool(p)
        for k, v in ops.items():
            rows.append(
                (f"pool_{k} of 1,000 rows", _fmt(_median(v)) + " ms", f"median of {reps_read}")
            )

        # 6. merge latency (delete 1,000 + append 1,000 rows), last because it changes main
        merges = []
        for i in range(3):
            p = e.create_pool("m")
            w = _writer(e, p)
            e.pool_delete(w, "taxi", _rows(700_000 + 10_000 * i))
            e.pool_write(w, "taxi", spare)
            t0 = time.perf_counter()
            out = e.merge_pool(p)
            merges.append(_ms(t0))
            assert out["tables"]["taxi"] == {"added": CHUNK, "removed": CHUNK}, out
        rows.append(
            (
                "merge_pool (delete 1,000 + append 1,000)",
                _fmt(_median(merges)) + " ms",
                "median of 3",
            )
        )
    finally:
        e.close()
        shutil.rmtree(state, ignore_errors=True)
    return rows


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m ukaidb.bench.legacy.branchbench")
    ap.add_argument("--root", default="data/lake_bench", help="fresh DuckLake directory")
    ap.add_argument("--source", default="data/real.duckdb", help="DuckDB file with a taxi table")
    ap.add_argument("--quick", action="store_true", help="first 1M rows, fewer repetitions")
    a = ap.parse_args(argv)
    rows = run(Path(a.root), a.source, a.quick)
    mode = "quick: first 1M rows" if a.quick else "full: 9.5M rows"
    print(f"\nBranchBench-style microbenchmark, DuckLake pools ({mode}).")
    print(f"Read query: `{QUERY}`; cache disabled; REAL data (taxi), REAL timings.\n")
    print("| measurement | result | note |")
    print("|---|---|---|")
    for name, res, note in rows:
        print(f"| {name} | {res} | {note} |")


if __name__ == "__main__":
    main()
