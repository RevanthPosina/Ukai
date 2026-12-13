"""Engine replay: re-run a logged run's SQL stream through a fresh AgentEngine (offline, free).

Unlike bench/legacy/replay.py (which studies logs without a database), this drives the real engine:
cache on, derivation on or off, one session per agent_id, successful rows in ts order. Every
derived result is compared with a fresh execution of the same SQL on the same backend, so the
numbers measure the shipped derivation path (including Q's column names from binding) end to
end. The database is copied to a temp dir first: the backend writes its snapshot table.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.legacy import replay as R
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.derive import analyze
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota

_OK = ("executed", "cache_hit", "deduped", "derived")
MODES = {"on": True, "off": False}


def load_stream(seed_dir: Path) -> list[dict[str, Any]]:
    """Successful rows of a seed's query log in ts order."""
    rows = []
    for line in (seed_dir / "query_log.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("outcome") in ("executed", "cache_hit", "deduped") and r.get("sql"):
            rows.append(r)
    rows.sort(key=lambda r: r.get("ts") or 0.0)
    return rows


def _verify(sql: str, derived, actual) -> str:
    qp = analyze(sql)
    if not qp.ok:  # cannot happen for a derived query; count it as wrong, never hide it
        return "derived_wrong"
    return R.verify(qp, derived, actual, R.REL_TOL)


def replay_stream(db: str, stream: list[dict[str, Any]], derive: bool) -> dict[str, Any]:
    state = Path(tempfile.mkdtemp(prefix="ukai-engine-replay-"))
    backend = DuckDBBackend(db)
    engine = AgentEngine(
        backend,
        state_dir=state,
        derive_enabled=derive,
        default_quota=AgentQuota(),
    )
    sessions: dict[str, Any] = {}
    outcomes: Counter[str] = Counter()
    verdicts: Counter[str] = Counter()
    wrong: list[dict[str, Any]] = []
    scan_rows = 0
    t0 = time.perf_counter()
    try:
        for r in stream:
            if r.get("pool_id"):
                outcomes["skipped_pool"] += 1
                continue
            agent = str(r.get("agent_id"))
            s = sessions.get(agent) or sessions.setdefault(agent, engine.session(agent))
            params = json.loads(r["params"]) if r.get("params") else None
            try:
                res = engine.run(s, r["sql"], params)
            except UkaiError:
                outcomes["error"] += 1
                continue
            outcomes[res.outcome] += 1
            if res.outcome == "executed":
                scan_rows += int(res.actual_scan_rows or 0)
            elif res.outcome == "derived":
                sid = f"fresh-{time.monotonic_ns()}"
                backend.open_session(sid)
                try:
                    actual = backend.execute(sid, r["sql"], params).table
                finally:
                    backend.close_session(sid)
                v = _verify(r["sql"], res.table, actual)
                verdicts[v.removeprefix("derived_")] += 1
                if v == "derived_wrong":
                    wrong.append({"sql": r["sql"]})
    finally:
        engine.close()
        shutil.rmtree(state, ignore_errors=True)
    n = sum(outcomes[k] for k in ("executed", "cache_hit", "deduped", "derived", "error"))
    reused = outcomes["cache_hit"] + outcomes["deduped"] + outcomes["derived"]
    return {
        "queries": n,
        "outcomes": {
            k: outcomes[k] for k in ("executed", "cache_hit", "derived", "deduped", "error")
        },
        "skipped_pool": outcomes["skipped_pool"],
        "reuse_rate": reused / n if n else 0.0,
        "scan_rows": scan_rows,
        "derived_ok": verdicts["ok"],
        "derived_tie": verdicts["tie"],
        "derived_wrong": verdicts["wrong"],
        "wrong": wrong,
        "wall_s": time.perf_counter() - t0,
    }


def _sum(per_seed: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "seeds": len(per_seed),
        "outcomes": {
            k: sum(s["outcomes"][k] for s in per_seed)
            for k in ("executed", "cache_hit", "derived", "deduped", "error")
        },
    }
    for k in ("queries", "scan_rows", "derived_ok", "derived_tie", "derived_wrong", "wall_s"):
        out[k] = sum(s[k] for s in per_seed)
    reused = sum(out["outcomes"][k] for k in ("cache_hit", "derived", "deduped"))
    out["reuse_rate"] = reused / out["queries"] if out["queries"] else 0.0
    out["wrong"] = [w for s in per_seed for w in s["wrong"]]
    return out


def engine_replay(
    run_dir: str | Path, condition: str, db: str | Path, modes: list[str]
) -> dict[str, Any]:
    run_dir, db = Path(run_dir), Path(db)
    seeds = sorted(
        p for p in (run_dir / condition).glob("seed*") if (p / "query_log.jsonl").exists()
    )
    tmp = Path(tempfile.mkdtemp(prefix="ukai-db-copy-"))
    try:
        copy = tmp / "copy.duckdb"
        shutil.copyfile(db, copy)  # the real database is never opened by the engine
        wal = Path(str(db) + ".wal")
        if wal.exists():
            shutil.copyfile(wal, Path(str(copy) + ".wal"))
        streams = [load_stream(s) for s in seeds]
        result: dict[str, Any] = {}
        for m in modes:
            result[m] = _sum([replay_stream(str(copy), st, MODES[m]) for st in streams])
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def format_markdown(result: dict[str, Any]) -> str:
    cols = list(result)
    out = ["| metric | " + " | ".join(f"derive {m}" for m in cols) + " |"]
    out.append("|---|" + "---|" * len(cols))

    def row(label: str, f: Any) -> None:
        out.append(f"| {label} | " + " | ".join(f(result[m]) for m in cols) + " |")

    row("queries", lambda r: f"{r['queries']:,}")
    for k in ("executed", "cache_hit", "derived", "deduped", "error"):
        row(k, lambda r, k=k: f"{r['outcomes'][k]:,}")
    row("reuse rate", lambda r: f"{100 * r['reuse_rate']:.1f}%")
    row("scan rows (actual)", lambda r: f"{r['scan_rows']:,}")
    row(
        "derived ok / tie / wrong",
        lambda r: f"{r['derived_ok']} / {r['derived_tie']} / {r['derived_wrong']}",
    )
    row("wall s", lambda r: f"{r['wall_s']:.1f}")
    for m in cols:
        for w in result[m]["wrong"]:
            out.append(f"\nWRONG (derive {m}): {w['sql']}")
    return "\n".join(out)
