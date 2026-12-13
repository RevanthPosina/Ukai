"""Phase 3 acceptance tests: scorecard, lint warnings, LIMIT-aware estimate, tool envelope.

Contract: docs/history/phase3_plan.md. Tables from conftest: trips (50k rows), big (1M rows).
"""

from __future__ import annotations

import json

import pytest

from ukaidb.agents.tools import ToolBox
from ukaidb.engine.session import Budget

SCORECARD_KEYS = {
    "served_from",
    "rows_scanned",
    "est_rows",
    "budget_used_pct",
    "result_rows",
    "warnings",
    "cost_rank",
}


def warnings(engine, sql, session=None):
    s = session or engine.session("lint")
    return engine.run(s, sql).scorecard["warnings"]


# ---------- shape and provenance ----------


def test_scorecard_on_executed_and_cache_hit(engine):
    s = engine.session("a1")
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city"
    r1 = engine.run(s, q)
    sc = r1.scorecard
    assert set(sc) == SCORECARD_KEYS  # nothing else, in particular no correctness signal
    assert sc["served_from"] == "fresh"
    assert sc["rows_scanned"] == r1.actual_scan_rows
    assert sc["est_rows"] == r1.est_scan_rows
    assert sc["result_rows"] == r1.table.num_rows
    assert sc["budget_used_pct"] is None  # no session budget set
    r2 = engine.run(engine.session("a2"), q)
    assert r2.outcome == "cache_hit"
    assert r2.scorecard["served_from"] == "cache"
    assert r2.scorecard["rows_scanned"] == 0
    assert r2.scorecard["cost_rank"] == "low"


def test_scorecard_is_logged(engine):
    s = engine.session("a1")
    r = engine.run(s, "SELECT count(*) AS n FROM trips")
    row = engine.read_log()[-1]
    assert json.loads(row["scorecard"]) == r.scorecard


def test_budget_used_pct(engine):
    s = engine.session("a1", budget=Budget(max_scan_rows=200_000))
    r = engine.run(s, "SELECT sum(fare) AS f FROM trips")  # count(*) is answered from metadata
    assert r.scorecard["budget_used_pct"] == pytest.approx(100.0 * r.actual_scan_rows / 200_000)


def test_cost_rank_bands(engine):
    s = engine.session("a1")
    full = engine.run(s, "SELECT sum(fare) AS f FROM trips").scorecard
    assert full["cost_rank"] == "high"  # whole table
    tiny = engine.run(s, "SELECT count(*) AS n FROM trips WHERE id = 7").scorecard
    assert tiny["cost_rank"] == "low"


# ---------- LIMIT-aware estimate ----------


def test_limit_caps_estimate_for_streaming_plans(engine):
    s = engine.session("a1")
    r = engine.run(s, "SELECT * FROM big LIMIT 5")
    assert r.est_scan_rows is not None and r.est_scan_rows <= 5
    r = engine.run(s, "SELECT x FROM big WHERE x > 10 LIMIT 7")
    assert r.est_scan_rows <= 7


def test_limit_does_not_cap_blocking_plans(engine):
    s = engine.session("a1")
    agg = engine.run(s, "SELECT sum(x) AS n FROM big LIMIT 5")
    assert agg.est_scan_rows >= 500_000  # aggregate below the limit reads everything
    srt = engine.run(s, "SELECT x FROM big ORDER BY x LIMIT 5")
    assert srt.est_scan_rows >= 500_000  # top-n still reads every row


def test_estimate_api_uses_same_estimate(engine):
    s = engine.session("a1")
    assert engine.estimate(s, "SELECT * FROM big LIMIT 5")["est_scan_rows"] <= 5


# ---------- lint warnings ----------


def test_full_scan_large_table(engine):
    # raw rows from a large table with no filter or limit
    assert "full_scan_large_table" in warnings(engine, "SELECT x FROM big")
    # whole-table aggregates are legitimate, as are filtered or limited reads
    assert "full_scan_large_table" not in warnings(engine, "SELECT sum(x) AS s FROM big")
    assert "full_scan_large_table" not in warnings(engine, "SELECT x FROM big WHERE x < 10")
    assert "full_scan_large_table" not in warnings(engine, "SELECT * FROM big LIMIT 10")
    assert "full_scan_large_table" not in warnings(engine, "SELECT id FROM trips")


def test_cross_join(engine):
    assert "cross_join" in warnings(
        engine, "SELECT count(*) AS n FROM trips a, trips b WHERE a.id < 3 AND b.id < 3"
    )
    assert "cross_join" not in warnings(
        engine, "SELECT count(*) AS n FROM trips a JOIN trips b ON a.id = b.id"
    )
    assert "cross_join" not in warnings(
        engine, "SELECT count(*) AS n FROM trips a, trips b WHERE a.id = b.id"
    )


def test_cross_join_ignores_single_row_combinations(engine):
    # held-out false positives: DuckDB joins single-row aggregates with CROSS_PRODUCT
    multi_distinct = (
        "SELECT count(DISTINCT city) AS c, count(DISTINCT day) AS d, sum(fare) AS f FROM trips"
    )
    assert "cross_join" not in warnings(engine, multi_distinct)
    scalar_sub = (
        "SELECT (SELECT count(*) FROM trips WHERE fare > 10) AS a, "
        "(SELECT sum(x) FROM big WHERE x < 5) AS b"
    )
    assert "cross_join" not in warnings(engine, scalar_sub)


def test_select_star(engine):
    assert "select_star" in warnings(engine, "SELECT * FROM big WHERE x < 100000")
    assert "select_star" not in warnings(engine, "SELECT * FROM big LIMIT 10")
    assert "select_star" not in warnings(engine, "SELECT * FROM trips WHERE id < 10")


def test_repeated_query_is_per_session(engine):
    q = "SELECT count(*) AS n FROM trips WHERE fare > 10"
    s = engine.session("a1")
    assert "repeated_query" not in warnings(engine, q, s)
    assert "repeated_query" in warnings(engine, q, s)
    assert "repeated_query" not in warnings(engine, q, engine.session("a2"))


def test_clean_query_has_no_warnings(engine):
    assert warnings(engine, "SELECT city, count(*) AS n FROM trips GROUP BY city") == []


# ---------- tool envelope ----------


def test_toolbox_includes_scorecard_only_when_enabled(engine):
    s = engine.session("a1")
    on = ToolBox(engine, s, row_cap=3, scorecard=True).run_query(
        "SELECT id FROM trips WHERE id <= 10"
    )
    assert on["truncated"] is True
    assert "truncated_result" in on["scorecard"]["warnings"]
    assert set(on["scorecard"]) == SCORECARD_KEYS | {"truncated"}
    off = ToolBox(engine, s, row_cap=3).run_query("SELECT id FROM trips WHERE id <= 10")
    assert "scorecard" not in off


def test_toolbox_scorecard_does_not_mutate_engine_scorecard(engine):
    s = engine.session("a1")
    tb = ToolBox(engine, s, row_cap=3, scorecard=True)
    tb.run_query("SELECT id FROM trips WHERE id <= 10")
    logged = json.loads(engine.read_log()[-1]["scorecard"])
    assert "truncated_result" not in logged["warnings"]  # tool-level warning only
