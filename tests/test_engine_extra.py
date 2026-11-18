import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota, Budget

from .conftest import N_TRIPS, RUNAWAY, CountingBackend, FakeClock, seed


def test_params_query_admitted_and_cached_per_value(engine, backend):
    s = engine.session("a1", budget=Budget(max_scan_rows=10**9))
    q = "SELECT count(*) AS n FROM trips WHERE day > ?"
    est = engine.estimate(s, q, [3])
    assert est["est_scan_rows"] > 0
    r1 = engine.run(s, q, [3])
    assert r1.outcome == "executed" and r1.est_scan_rows is not None
    assert engine.run(s, q, [3]).outcome == "cache_hit"
    r3 = engine.run(s, q, [10])
    assert r3.outcome == "executed"  # different param value: different fingerprint
    assert r3.table.column("n")[0].as_py() != r1.table.column("n")[0].as_py()


def test_params_query_respects_scan_budget(engine):
    s = engine.session("a1", budget=Budget(max_scan_rows=10))
    with pytest.raises(UkaiError) as ei:
        engine.run(s, "SELECT sum(fare) FROM trips WHERE day > ?", [0])
    assert ei.value.code == "budget_scan_rows"


def test_cache_disabled_disables_single_flight(tmp_path):
    backend = CountingBackend(delay_s=0.3)
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_enabled=False)
    seed(e)
    q = "SELECT city, sum(fare) AS f FROM trips GROUP BY city ORDER BY city"
    sessions = [e.session(f"agent{i}") for i in range(4)]
    before = backend.executions
    barrier = threading.Barrier(4)

    def go(s):
        barrier.wait()
        return e.run(s, q)

    with ThreadPoolExecutor(4) as ex:
        res = list(ex.map(go, sessions))
    assert backend.executions - before == 4
    assert [r.outcome for r in res] == ["executed"] * 4
    e.close()


def test_killed_wall_time_debits_bucket(backend, tmp_path):
    clk = FakeClock()
    e = AgentEngine(backend, state_dir=tmp_path / "s", clock=clk, cache_enabled=False)
    seed(e)
    e.set_quota("a1", AgentQuota(capacity=10**9, refill_per_s=0.0))
    s = e.session("a1", budget=Budget(max_wall_ms=200))
    before = e.budgets.bucket("a1").available()
    with pytest.raises(UkaiError) as ei:
        e.run(s, RUNAWAY)
    assert ei.value.code == "killed_wall_time"
    assert e.budgets.bucket("a1").available() < before
    e.close()


def test_rejected_run_does_not_debit(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_enabled=False)
    seed(e)
    e.set_quota("a1", AgentQuota(capacity=10 * N_TRIPS, refill_per_s=0.0))
    s = e.session("a1", budget=Budget(max_scan_rows=10))
    with pytest.raises(UkaiError):
        e.run(s, "SELECT sum(fare) FROM trips")
    assert e.budgets.bucket("a1").available() == 10 * N_TRIPS
    e.close()


def test_kill_before_execute_starts_is_not_lost(tmp_path):
    backend = CountingBackend(delay_s=0.5)  # delay sits before the real execute
    e = AgentEngine(backend, state_dir=tmp_path / "s")
    seed(e)
    s = e.session("a1")
    q = "SELECT count(*) AS n FROM trips"
    out: list = []

    def go():
        try:
            out.append(e.run(s, q))
        except UkaiError as err:
            out.append(err)

    t = threading.Thread(target=go)
    t.start()
    time.sleep(0.1)
    e.kill(s)
    t.join(10)
    assert not t.is_alive()
    assert isinstance(out[0], UkaiError) and out[0].code == "killed"
    assert e.stats()["cache_entries"] == 0  # discarded, not cached
    assert e.read_log()[-1]["outcome"] == "killed"
    assert e.run(s, q).outcome == "executed"  # session reusable, flag cleared
    e.close()
