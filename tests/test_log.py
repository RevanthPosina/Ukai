import json

import pytest

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.synthetic import make_big, make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.log import LOG_FIELDS
from ukaidb.engine.session import Budget

from .conftest import N_TRIPS, CountingBackend, seed


def test_one_row_per_call_with_full_schema(engine):
    s = engine.session("a1", budget=Budget(max_scan_rows=10**9))
    engine.run(s, "SELECT sum(fare) FROM trips", task_id="t1")
    engine.run(s, "SELECT sum(fare) FROM trips")
    for bad in ["DROP TABLE trips", "SELECT nope FROM trips"]:
        with pytest.raises(UkaiError):
            engine.run(s, bad)
    rows = engine.read_log()
    assert len(rows) == 4
    assert all(set(LOG_FIELDS) <= r.keys() for r in rows)
    assert [r["outcome"] for r in rows] == ["executed", "cache_hit", "rejected", "error"]
    ex = rows[0]
    assert ex["task_id"] == "t1" and ex["agent_id"] == "a1"
    assert ex["est_scan_rows"] == N_TRIPS and ex["actual_scan_rows"] == N_TRIPS
    assert ex["rows_returned"] == 1 and ex["result_ref"]
    assert json.loads(ex["snapshot_ids"]).keys() == {"trips"}
    assert rows[1]["served_from"] == ex["query_id"]
    assert rows[1]["fp_exact"] == ex["fp_exact"]
    assert rows[2]["error_code"] == "forbidden_statement"
    assert rows[3]["error_code"] == "sql_error"


def test_idempotency_returns_same_result_without_execution(engine, backend):
    s = engine.session("a1")
    q = "SELECT count(*) AS n FROM trips"
    r1 = engine.run(s, q, idempotency_key="k1")
    engine.append("trips", make_trips(5, start_id=N_TRIPS))  # snapshot changes
    before = backend.executions
    r2 = engine.run(s, q, idempotency_key="k1")
    assert backend.executions == before
    assert r2.table.equals(r1.table) and r2.replay_of == r1.provenance.query_id
    assert r2.provenance.snapshot_ids == r1.provenance.snapshot_ids
    with pytest.raises(UkaiError) as ei:
        engine.run(s, "SELECT 1", idempotency_key="k1")
    assert ei.value.code == "idempotency_conflict"
    # without the key, the fresh answer reflects the new snapshot
    assert engine.run(s, q).table.column("n")[0].as_py() == N_TRIPS + 5


def test_failed_attempt_does_not_pin_idempotency_key(engine):
    q = "SELECT sum(fare) AS f FROM trips"
    with pytest.raises(UkaiError):
        engine.run(engine.session("a1", budget=Budget(max_scan_rows=1)), q, idempotency_key="k")
    assert engine.run(engine.session("a1"), q, idempotency_key="k").outcome == "executed"


def test_log_rebuilds_cache_and_idempotency(tmp_path):
    db = str(tmp_path / "db.duckdb")
    state = tmp_path / "state"
    e1 = AgentEngine(DuckDBBackend(db), state_dir=state)
    seed(e1)
    s = e1.session("a1")
    qs = ["SELECT count(*) AS n FROM trips", "SELECT max(x) AS m FROM big"]
    first = [e1.run(s, q) for q in qs]
    e1.run(s, "SELECT min(fare) AS m FROM trips", idempotency_key="idem")
    e1.append("big", make_big(3))
    e1.close()

    b2 = CountingBackend(db)
    e2 = AgentEngine(b2, state_dir=state)  # rebuild=True by default
    s2 = e2.session("a2")
    r = e2.run(s2, qs[0])
    assert r.outcome == "cache_hit" and r.table.equals(first[0].table)
    assert e2.run(s2, qs[1]).outcome == "executed"  # big was written: stale entry not loaded
    assert e2.run(s2, "SELECT min(fare) AS m FROM trips", idempotency_key="idem").replay_of
    assert b2.executions == 1
    e2.close()


def test_rebuild_against_different_database_loads_nothing(tmp_path):
    state = tmp_path / "state"
    e1 = AgentEngine(DuckDBBackend(), state_dir=state)
    seed(e1)
    e1.run(e1.session("a"), "SELECT count(*) AS n FROM trips")
    e1.close()
    e2 = AgentEngine(DuckDBBackend(), state_dir=state)
    seed(e2)  # same data, new database => new snapshot ids => no false hits
    assert e2.run(e2.session("a"), "SELECT count(*) AS n FROM trips").outcome == "executed"
    e2.close()
