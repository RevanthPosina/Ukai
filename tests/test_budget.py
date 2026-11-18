import pytest

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota, Budget

from .conftest import N_TRIPS, FakeClock, seed


def test_scan_budget_rejects_before_execution(engine, backend):
    s = engine.session("a1", budget=Budget(max_scan_rows=1000))
    before = backend.executions
    with pytest.raises(UkaiError) as ei:
        engine.run(s, "SELECT sum(fare) FROM trips")
    e = ei.value
    assert e.code == "budget_scan_rows" and e.retryable
    assert e.estimated == N_TRIPS and e.budget == 1000
    assert e.hint and e.query_id
    assert backend.executions == before  # nothing ran
    row = engine.read_log()[-1]
    assert row["outcome"] == "rejected" and row["error_code"] == "budget_scan_rows"
    assert row["est_scan_rows"] == N_TRIPS and row["actual_scan_rows"] is None
    d = e.to_dict()
    assert {"code", "estimated", "budget", "hint", "retryable"} <= d.keys()


def test_cached_result_bypasses_scan_budget(engine):
    q = "SELECT sum(fare) AS f FROM trips"
    engine.run(engine.session("rich"), q)
    poor = engine.session("poor", budget=Budget(max_scan_rows=10))
    assert engine.run(poor, q).outcome == "cache_hit"


def test_rows_returned_limit(engine):
    s = engine.session("a1", budget=Budget(max_rows_returned=100))
    with pytest.raises(UkaiError) as ei:
        engine.run(s, "SELECT id FROM trips")
    assert ei.value.code == "result_too_large"
    assert engine.read_log()[-1]["outcome"] == "rejected"
    assert engine.run(s, "SELECT id FROM trips ORDER BY id LIMIT 100").table.num_rows == 100


def test_agent_quota_token_bucket(backend, tmp_path):
    clk = FakeClock()
    e = AgentEngine(backend, state_dir=tmp_path / "s", clock=clk, cache_enabled=False)
    seed(e)
    e.set_quota("a1", AgentQuota(capacity=2 * N_TRIPS, refill_per_s=N_TRIPS / 10))
    s = e.session("a1")
    q = "SELECT sum(fare) FROM trips"
    e.run(s, q)
    e.run(s, q)
    with pytest.raises(UkaiError) as ei:
        e.run(s, q)
    assert ei.value.code == "budget_agent_rate" and ei.value.retryable
    other = e.session("a2")  # other agents unaffected
    e.run(other, q)
    clk.advance(10)  # refills one query's worth
    e.run(s, q)
    e.close()


def test_estimate_dry_run(engine, backend):
    s = engine.session("a1", budget=Budget(max_scan_rows=10))
    before = backend.executions
    est = engine.estimate(s, "SELECT sum(fare) FROM trips")
    assert est["est_scan_rows"] == N_TRIPS and est["would_admit"] is False
    assert est["cached"] is False and est["fp_exact"]
    assert backend.executions == before
