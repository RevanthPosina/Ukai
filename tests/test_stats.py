"""Phase 8C acceptance tests: query_stats, a per-shape summary of the query log
(adapted from PG19 pg_stat_statements).

Contract: docs/history/phase8_plan.md "8C" and docs/DECISIONS.md "Phase 8 contracts".
"""

from __future__ import annotations

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.session import Budget

from .conftest import CountingBackend, seed

KEYS = {
    "key",
    "calls",
    "executed",
    "cache_hit",
    "derived",
    "deduped",
    "replay",
    "rejected",
    "killed",
    "error",
    "agents",
    "rows_scanned",
    "rows_saved",
    "p50_ms",
    "p95_ms",
    "example_sql",
}
BY_CITY = "SELECT city, count(*) AS n, sum(fare) AS f FROM trips GROUP BY city"
DERIVABLE = "SELECT city AS c, count(*) AS cnt FROM trips GROUP BY 1"


def workload(e):
    a, b = e.session("a"), e.session("b")
    e.run(a, "SELECT count(*) AS n FROM trips WHERE fare > 10")
    e.run(b, "SELECT count(*) AS n FROM trips WHERE fare > 10")  # cache hit
    e.run(b, "SELECT count(*) AS n FROM trips WHERE fare > 20")  # same shape, other literal
    e.run(a, BY_CITY)
    e.run(b, DERIVABLE)  # derived
    e.run(a, BY_CITY, idempotency_key="k")
    e.run(a, BY_CITY, idempotency_key="k")  # replay
    try:
        e.run(e.session("c", budget=Budget(max_scan_rows=1)), "SELECT sum(x) AS s FROM big")
    except Exception:
        pass


def by_key(rows):
    return {r["key"]: r for r in rows}


def test_counts_per_shape(engine):
    workload(engine)
    rows = engine.query_stats()
    assert all(set(r) >= KEYS for r in rows)
    assert [r["calls"] for r in rows] == sorted((r["calls"] for r in rows), reverse=True)
    fare = next(r for r in rows if "fare >" in r["example_sql"])
    assert (fare["calls"], fare["executed"], fare["cache_hit"]) == (
        3,
        2,
        1,
    )  # literals -> one shape
    assert fare["agents"] == 2
    city = next(r for r in rows if r["example_sql"] == BY_CITY)
    assert city["replay"] == 1 and city["calls"] == 3
    assert sum(r["derived"] for r in rows) == 1
    assert sum(r["rejected"] for r in rows) == 1
    assert sum(r["calls"] for r in rows) == len(engine.log.read())


def test_rows_saved_follows_sources_to_the_executed_root(engine):
    workload(engine)
    log = {r["query_id"]: r for r in engine.log.read()}

    def root(r):
        while r["outcome"] != "executed":
            r = log[r.get("replay_of") or r["served_from"]]
        return r

    expected = sum(
        root(r)["actual_scan_rows"] or 0
        for r in log.values()
        if r["outcome"] in ("cache_hit", "derived", "deduped") or r.get("replay_of")
    )
    rows = engine.query_stats()
    assert sum(r["rows_saved"] for r in rows) == expected > 0
    assert sum(r["rows_scanned"] for r in rows) == sum(
        r["actual_scan_rows"] or 0 for r in log.values()
    )


def test_by_agent_and_since(engine):
    workload(engine)
    agents = by_key(engine.query_stats(by="agent"))
    assert set(agents) == {"a", "b", "c"} and agents["c"]["rejected"] == 1
    future = max(r["ts"] for r in engine.log.read()) + 1
    assert engine.query_stats(since=future) == []


def test_rebuilds_identically_from_the_log(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s")
    seed(e)
    workload(e)
    before = e.query_stats()
    e.close()
    e2 = AgentEngine(CountingBackend(), state_dir=tmp_path / "s")
    assert e2.query_stats() == before
    e2.close()
