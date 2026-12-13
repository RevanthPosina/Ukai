"""Phase 8B acceptance tests: explain, a dry run of the run() pipeline (adapted from PG19 EXPLAIN).

Contract: docs/history/phase8_plan.md "8B" and docs/DECISIONS.md "Phase 8 contracts".
"""

from __future__ import annotations

import threading
import time

import pytest

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.session import Budget

from .conftest import CountingBackend, seed

BY_CITY = "SELECT city, count(*) AS n, sum(fare) AS f FROM trips GROUP BY city"
DERIVABLE = "SELECT city AS c, count(*) AS cnt FROM trips GROUP BY 1"
Q = "SELECT city, avg(fare) AS a FROM trips GROUP BY city"

KEYS = {
    "safety",
    "fp_exact",
    "fp_shape",
    "snapshot_ids",
    "would_serve",
    "source_query_id",
    "est_scan_rows",
    "scan_nodes",
    "admission",
    "warnings",
}


def nlog(e):
    return len(e.log.read())


def test_execute_then_cache_hit_matches_run(engine):
    s = engine.session("a")
    x = engine.explain(s, Q)
    assert set(x) >= KEYS
    assert (x["safety"], x["would_serve"], x["admission"]) == ("ok", "execute", "admit")
    assert x["source_query_id"] is None and x["est_scan_rows"] > 0
    r = engine.run(s, Q)
    assert r.outcome == "executed"
    x2 = engine.explain(engine.session("b"), Q)
    assert x2["would_serve"] == "cache_hit"
    assert x2["source_query_id"] == r.provenance.query_id
    assert x2["fp_exact"] == x["fp_exact"] == r.provenance.fp_exact
    assert engine.run(engine.session("b"), Q).outcome == "cache_hit"


def test_derived_matches_run(engine):
    src = engine.run(engine.session("a"), BY_CITY)
    x = engine.explain(engine.session("b"), DERIVABLE)
    assert x["would_serve"] == "derived"
    assert x["source_query_id"] == src.provenance.query_id
    assert engine.run(engine.session("b"), DERIVABLE).outcome == "derived"


def test_inflight(tmp_path):
    e = AgentEngine(CountingBackend(delay_s=1.0), state_dir=tmp_path / "s")
    seed(e)
    t = threading.Thread(target=lambda: e.run(e.session("a"), Q))
    t.start()
    try:
        deadline = time.monotonic() + 0.9
        x = None
        while time.monotonic() < deadline:
            x = e.explain(e.session("b"), Q)
            if x["would_serve"] == "inflight":
                break
            time.sleep(0.02)
        assert x is not None and x["would_serve"] == "inflight"
        assert x["source_query_id"] is not None
    finally:
        t.join()
        e.close()


def test_safety_is_reported_not_raised(engine):
    x = engine.explain(engine.session("a"), "DROP TABLE trips")
    assert x["safety"] == "forbidden_statement"
    assert x["would_serve"] is None and x["admission"] is None


def test_admission_is_reported_and_agrees_with_run(engine):
    s = engine.session("a", budget=Budget(max_scan_rows=10))
    x = engine.explain(s, Q)
    assert x["would_serve"] == "execute" and x["admission"] == "budget_scan_rows"
    with pytest.raises(Exception) as ei:
        engine.run(s, Q)
    assert getattr(ei.value, "code", None) == "budget_scan_rows"


def test_cache_hit_is_admitted_even_over_budget(engine):
    engine.run(engine.session("a"), Q)
    x = engine.explain(engine.session("b", budget=Budget(max_scan_rows=10)), Q)
    assert (x["would_serve"], x["admission"]) == ("cache_hit", "admit")


def test_warnings(engine):
    x = engine.explain(engine.session("a"), "SELECT * FROM big")
    assert "full_scan_large_table" in x["warnings"] and "select_star" in x["warnings"]
    assert "repeated_query" not in x["warnings"]


def test_no_side_effects(engine):
    s = engine.session("a")
    engine.run(s, Q)
    n0, st0 = nlog(engine), engine.stats()
    for _ in range(3):
        engine.explain(s, Q)
        engine.explain(s, BY_CITY)
    assert nlog(engine) == n0
    assert engine.stats() == st0
    r = engine.run(s, BY_CITY)  # explain did not mark it as seen: no repeated_query
    assert r.outcome == "executed"
    assert "repeated_query" not in (r.scorecard or {}).get("warnings", [])


def test_unknown_pool_raises(engine):
    from ukaidb.engine.errors import UkaiError

    s = engine.session("a")
    s.pool_id = "nope"
    with pytest.raises(UkaiError):
        engine.explain(s, Q)


def test_estimate_keeps_its_keys(engine):
    assert set(engine.estimate(engine.session("a"), Q)) == {
        "fp_exact",
        "fp_shape",
        "est_scan_rows",
        "scan_nodes",
        "cached",
        "would_admit",
    }
