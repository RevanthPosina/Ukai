import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import Budget

from .conftest import N_TRIPS, RUNAWAY, CountingBackend, fresh, seed


def _run_in_thread(engine, s, sql, out):
    def go():
        try:
            out.append(engine.run(s, sql))
        except UkaiError as e:
            out.append(e)

    t = threading.Thread(target=go)
    t.start()
    return t


def test_kill_runaway_while_other_session_completes(engine, backend):
    a = engine.session("agentA")
    b = engine.session("agentB")
    out: list = []
    t = _run_in_thread(engine, a, RUNAWAY, out)
    time.sleep(0.3)
    # B runs many distinct queries while A is running
    for d in range(1, 11):
        q = f"SELECT count(*) AS n FROM trips WHERE day >= {d}"
        assert engine.run(b, q).table.equals(fresh(backend, q))
    assert t.is_alive()  # A still running
    engine.kill(a)
    t.join(10)
    assert not t.is_alive()
    assert isinstance(out[0], UkaiError) and out[0].code == "killed"
    assert engine.read_log()[-1]["outcome"] == "killed"
    # A's session is reusable after the kill
    assert engine.run(a, "SELECT 1 AS one").table.num_rows == 1


def test_wall_time_watchdog_kills_only_offender(engine, backend):
    a = engine.session("agentA", budget=Budget(max_wall_ms=300))
    b = engine.session("agentB")
    out: list = []
    t0 = time.monotonic()
    t = _run_in_thread(engine, a, RUNAWAY, out)
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city"
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(lambda _: engine.run(b, q).table, range(8)))
    t.join(10)
    assert not t.is_alive() and time.monotonic() - t0 < 5
    assert isinstance(out[0], UkaiError) and out[0].code == "killed_wall_time"
    assert out[0].retryable and out[0].budget == 300
    truth = fresh(backend, q)
    assert all(r.equals(truth) for r in results)


def test_single_flight_dedup(tmp_path):
    backend = CountingBackend(delay_s=0.5)
    e = AgentEngine(backend, state_dir=tmp_path / "s")
    seed(e)
    q = "SELECT city, sum(fare) AS f FROM trips GROUP BY city ORDER BY city"
    sessions = [e.session(f"agent{i}") for i in range(6)]
    before = backend.executions
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(lambda s: e.run(s, q), sessions))
    assert backend.executions - before == 1
    outcomes = sorted(r.outcome for r in res)
    assert outcomes.count("executed") == 1
    assert all(o in ("deduped", "cache_hit") for o in outcomes if o != "executed")
    assert outcomes.count("deduped") >= 1
    assert all(r.table.equals(res[0].table) for r in res)
    e.close()


def test_follower_not_failed_by_leader_budget(tmp_path):
    backend = CountingBackend(delay_s=0.3)
    e = AgentEngine(backend, state_dir=tmp_path / "s")
    seed(e)
    q = "SELECT sum(fare) AS f FROM trips"
    leader = e.session("poor", budget=Budget(max_wall_ms=100))
    follower = e.session("rich")
    out: list = []
    t = _run_in_thread(e, leader, q, out)
    time.sleep(0.05)
    r = e.run(follower, q)  # leader is killed by its own watchdog; follower must still succeed
    t.join(10)
    assert r.table.column("f")[0].as_py() == pytest.approx(fresh(backend, q).column("f")[0].as_py())
    assert isinstance(out[0], UkaiError) and out[0].code == "killed_wall_time"
    e.close()


def test_snapshot_bump_during_flight_does_not_serve_stale(engine, backend):
    # A result computed before a write must not be cached under the post-write snapshot.
    s = engine.session("a1")
    q = "SELECT count(*) AS n FROM trips"
    r1 = engine.run(s, q)
    from ukaidb.bench.synthetic import make_trips

    engine.append("trips", make_trips(10, start_id=N_TRIPS))
    r2 = engine.run(s, q)
    assert r2.outcome == "executed"
    assert r2.table.column("n")[0].as_py() == r1.table.column("n")[0].as_py() + 10
