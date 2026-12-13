"""Engine overhead versus plain DuckDB: what AgentEngine adds to a query that is not reused.

Condition A is AgentEngine with reuse off, so it differs from plain DuckDB only by the
engine's own work (safety check, fingerprint, explain, estimate, budget, logging). This tool
measures that directly, offline and free (no LLM calls): every distinct successful SQL from
the given runs' condition-A logs is run through (a) raw DuckDB and (b) an AgentEngine with
cache and derivation off, over a DuckDBBackend on the same data.

Cold = the first execution of a query on a fresh connection (fresh engine, empty plan and
buffer state inside the process; the OS file cache is not dropped). Warm = after one warm-up,
the median of N timed repeats, raw and engine interleaved to cancel drift.

The database is copied to a temp dir (two copies, one per side) so the tool never takes a
write lock on, or modifies, the original: DuckDBBackend writes a snapshot table on open and
the original may be held by a running benchmark.

    python -m ukaidb.bench.legacy.overhead --runs data/runs/X data/runs/Y --db data/real.duckdb
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import duckdb

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota

DEFAULT_DB = "data/real.duckdb"


def logged_queries(runs: list[str], conditions: list[str]) -> list[tuple[str, list | None]]:
    """Distinct successful (sql, params) from the given conditions' logs, in first-seen order."""
    seen: dict[tuple[str, str | None], None] = {}
    for run in runs:
        for cond in conditions:
            for log in sorted(Path(run).glob(f"{cond}/seed*/query_log.jsonl")):
                for line in log.read_text(encoding="utf-8").splitlines():
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if r.get("outcome") == "executed" and r.get("sql") and not r.get("pool_id"):
                        seen.setdefault((r["sql"], r.get("params")), None)
    return [(sql, json.loads(p) if p else None) for sql, p in seen]


def _copy_db(db: Path, dst: Path) -> None:
    shutil.copyfile(db, dst)
    wal = Path(str(db) + ".wal")
    if wal.exists():
        shutil.copyfile(wal, Path(str(dst) + ".wal"))


class _Raw:
    def __init__(self, path: str) -> None:
        self.con = duckdb.connect(path, read_only=True)

    def run(self, sql: str, params: list | None) -> None:
        cur = self.con.cursor()
        try:
            rel = cur.sql(sql, params=params) if params else cur.sql(sql)
            if rel is not None:
                rel.to_arrow_table()
        finally:
            cur.close()

    def close(self) -> None:
        self.con.close()


class _Engine:
    def __init__(self, path: str, state: Path) -> None:
        self.engine = AgentEngine(
            DuckDBBackend(path),
            state_dir=state,
            cache_enabled=False,
            derive_enabled=False,
            default_quota=AgentQuota(),
            rebuild=False,
        )
        self.session = self.engine.session("overhead")

    def run(self, sql: str, params: list | None) -> None:
        self.engine.run(self.session, sql, params)

    def close(self) -> None:
        self.engine.close()


def _time(side, sql: str, params: list | None) -> float:
    t0 = time.perf_counter()
    side.run(sql, params)
    return (time.perf_counter() - t0) * 1000.0


def measure(
    queries: list[tuple[str, list | None]], db: str, repeats: int
) -> tuple[list[dict[str, Any]], int]:
    """Per query: cold and warm ms for raw and engine. Returns (rows, skipped)."""
    tmp = Path(tempfile.mkdtemp(prefix="ukai-overhead-"))
    raw_db, eng_db = str(tmp / "raw.duckdb"), str(tmp / "eng.duckdb")
    rows: list[dict[str, Any]] = []
    skipped = 0
    try:
        _copy_db(Path(db), Path(raw_db))
        _copy_db(Path(db), Path(eng_db))
        for i, (sql, params) in enumerate(queries):
            raw = _Raw(raw_db)
            eng = _Engine(eng_db, tmp / f"state{i}")
            try:
                try:
                    # alternate who goes first so neither side owns the OS-cache warming
                    if i % 2 == 0:
                        cr, ce = _time(raw, sql, params), _time(eng, sql, params)
                    else:
                        ce, cr = _time(eng, sql, params), _time(raw, sql, params)
                    _time(raw, sql, params)  # warm-up
                    _time(eng, sql, params)
                    wr: list[float] = []
                    we: list[float] = []
                    for k in range(repeats):
                        if k % 2 == 0:
                            wr.append(_time(raw, sql, params))
                            we.append(_time(eng, sql, params))
                        else:
                            we.append(_time(eng, sql, params))
                            wr.append(_time(raw, sql, params))
                except (duckdb.Error, UkaiError):
                    skipped += 1
                    continue
                rows.append(
                    {
                        "sql": sql,
                        "cold_raw": cr,
                        "cold_engine": ce,
                        "warm_raw": statistics.median(wr),
                        "warm_engine": statistics.median(we),
                    }
                )
            finally:
                raw.close()
                eng.close()
                shutil.rmtree(tmp / f"state{i}", ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rows, skipped


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(q * len(s)) - 1)]


def summarize(rows: list[dict[str, Any]], kind: str) -> dict[str, float]:
    raw = [r[f"{kind}_raw"] for r in rows]
    eng = [r[f"{kind}_engine"] for r in rows]
    added = [e - r for e, r in zip(eng, raw, strict=True)]
    tr, te = sum(raw), sum(eng)
    return {
        "n": len(rows),
        "raw_total_ms": tr,
        "engine_total_ms": te,
        "added_median_ms": statistics.median(added) if added else 0.0,
        "added_p90_ms": _pct(added, 0.9) if added else 0.0,
        "added_max_ms": max(added) if added else 0.0,
        "relative_overhead_pct": 100.0 * (te - tr) / tr if tr else 0.0,
    }


def format_table(rows: list[dict[str, Any]], skipped: int, repeats: int) -> str:
    out = [
        "| phase | queries | raw total ms | engine total ms | added median ms "
        "| added p90 ms | added max ms | total relative overhead |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for kind, label in (("cold", "cold (first run, fresh connection)"), ("warm", "warm")):
        s = summarize(rows, kind)
        out.append(
            f"| {label} | {s['n']} | {s['raw_total_ms']:.0f} | {s['engine_total_ms']:.0f} "
            f"| {s['added_median_ms']:.2f} | {s['added_p90_ms']:.2f} | {s['added_max_ms']:.2f} "
            f"| {s['relative_overhead_pct']:+.1f}% |"
        )
    out.append("")
    out.append(
        f"{len(rows)} distinct queries timed, {skipped} skipped (failed on either side); "
        f"warm = median of {repeats} repeats after one warm-up; added = engine minus raw per "
        "query; both sides return an Arrow table; engine has cache and derivation off. "
        "REAL queries and data, REAL timings."
    )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ukaidb.bench.legacy.overhead")
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--conditions", default="A", help="comma list of conditions whose logs to use")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    conds = [c.strip().upper() for c in a.conditions.split(",") if c.strip()]
    queries = logged_queries(a.runs, conds)
    if not queries:
        print(f"no successful queries in {conds} logs of {a.runs}", file=sys.stderr)
        return 2
    if not Path(a.db).exists():
        print(f"{a.db} not found; run python -m ukaidb.bench.datasets", file=sys.stderr)
        return 2
    rows, skipped = measure(queries, a.db, a.repeats)
    if a.json:
        print(
            json.dumps(
                {
                    "cold": summarize(rows, "cold"),
                    "warm": summarize(rows, "warm"),
                    "skipped": skipped,
                },
                indent=2,
            )
        )
    else:
        print(format_table(rows, skipped, a.repeats))
        cmd = "python -m ukaidb.bench.legacy.overhead " + " ".join(
            argv if argv is not None else sys.argv[1:]
        )
        print(f"\nCommand: `{cmd}`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
