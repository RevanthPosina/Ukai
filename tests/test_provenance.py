"""Phase 7 acceptance tests: write-event log and provenance graph.

Contract: docs/history/phase7_plan.md and docs/DECISIONS.md "Phase 7 contracts".
"""

from __future__ import annotations

import pytest

from ukaidb.bench.synthetic import make_big, make_trips
from ukaidb.engine.api import AgentEngine

from .conftest import N_TRIPS, CountingBackend, seed

Q_TRIPS = "SELECT city, count(*) AS n FROM trips GROUP BY city"
Q_BIG = "SELECT sum(x) AS s FROM big"


def event_ids(e):
    return [r["event_id"] for r in e.read_events()]


def last_event(e):
    return e.read_events()[-1]


# ---------- event log ----------


def test_seed_loads_are_events(engine):
    kinds = [r["kind"] for r in engine.read_events()]
    assert kinds == ["load_table", "load_table"]  # conftest.seed loads trips and big


def test_append_logs_one_event_with_chained_tokens(engine):
    s = engine.session("a")
    before = engine.run(s, Q_TRIPS).provenance.snapshot_ids["trips"]
    n0 = len(engine.read_events())
    engine.append("trips", make_trips(10, seed=2, start_id=N_TRIPS + 1))
    ev = engine.read_events()
    assert len(ev) == n0 + 1
    e1 = ev[-1]
    assert (e1["kind"], e1["table"], e1["before_token"]) == ("append", "trips", before)
    after = engine.run(s, Q_TRIPS).provenance.snapshot_ids["trips"]
    assert e1["after_token"] == after != before
    engine.append("trips", make_trips(10, seed=3, start_id=N_TRIPS + 11))
    assert last_event(engine)["before_token"] == after  # chain continues


def test_queries_do_not_write_events(engine):
    n0 = len(engine.read_events())
    s = engine.session("a")
    engine.run(s, Q_TRIPS)
    engine.run(s, Q_TRIPS)
    assert len(engine.read_events()) == n0


# ---------- lineage ----------


def test_lineage_of_cache_hit(engine):
    r1 = engine.run(engine.session("a"), Q_TRIPS)
    r2 = engine.run(engine.session("b"), Q_TRIPS)
    assert r2.outcome == "cache_hit"
    lin = engine.provenance().lineage(r2.provenance.query_id)
    assert lin["source"] == r1.provenance.query_id
    assert lin["chain"] == [r2.provenance.query_id, r1.provenance.query_id]
    assert lin["snapshots"] == r1.provenance.snapshot_ids
    load = next(x for x in engine.read_events() if x["table"] == "trips")
    assert load["event_id"] in lin["events"]


def test_lineage_of_derived_result(engine):
    src = engine.run(
        engine.session("a"), "SELECT city, count(*) AS n, sum(fare) AS f FROM trips GROUP BY city"
    )
    r = engine.run(engine.session("a"), Q_TRIPS)
    assert r.outcome == "derived"
    lin = engine.provenance().lineage(r.provenance.query_id)
    assert lin["source"] == src.provenance.query_id


def test_lineage_of_idempotent_replay(engine):
    s = engine.session("a")
    r1 = engine.run(s, Q_TRIPS, idempotency_key="k1")
    r2 = engine.run(s, Q_TRIPS, idempotency_key="k1")
    lin = engine.provenance().lineage(r2.provenance.query_id)
    assert lin["source"] == r1.provenance.query_id


# ---------- impact and why_invalidated ----------


def test_impact_of_append(engine):
    q1 = engine.run(engine.session("a"), Q_TRIPS).provenance.query_id
    q2 = engine.run(engine.session("b"), Q_TRIPS).provenance.query_id  # hit served from q1
    q3 = engine.run(engine.session("c"), Q_BIG).provenance.query_id
    engine.append("trips", make_trips(5, seed=4, start_id=N_TRIPS + 1))
    ev = last_event(engine)["event_id"]
    q4 = engine.run(engine.session("d"), Q_TRIPS).provenance.query_id  # after the event
    imp = engine.provenance().impact(ev)
    assert {q1, q2} <= set(imp["stale"])
    assert q3 not in imp["stale"] and q4 not in imp["stale"]
    assert imp["pinned"] == []
    assert set(imp["by_agent"]) >= {"a", "b"}


def test_why_invalidated(engine):
    q1 = engine.run(engine.session("a"), Q_TRIPS).provenance.query_id
    assert engine.provenance().why_invalidated(q1) == []
    engine.append("big", make_big(3))
    assert engine.provenance().why_invalidated(q1) == []  # other table
    engine.append("trips", make_trips(5, seed=5, start_id=N_TRIPS + 1))
    ev = last_event(engine)["event_id"]
    assert engine.provenance().why_invalidated(q1) == [ev]


# ---------- pools (DuckLake) ----------


@pytest.fixture
def lake(tmp_path):
    from ukaidb.backend.ducklake import DuckLakeBackend

    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(2_000, seed=1, start_id=1))
    yield e
    e.close()


@pytest.mark.ducklake
def test_every_pool_operation_is_one_event(lake):
    def bump(fn):
        n0 = len(set(event_ids(lake)))
        out = fn()
        assert len(set(event_ids(lake))) == n0 + 1, fn
        return out

    pid = bump(lambda: lake.create_pool("p"))
    assert last_event(lake)["kind"] == "create_pool" and last_event(lake)["pinned_tokens"]
    w = lake.session("w", role="writer", pool_id=pid)
    bump(lambda: lake.pool_write(w, "trips", make_trips(3, seed=2, start_id=10_001)))
    bump(lambda: lake.pool_delete(w, "trips", "id <= 5"))
    bump(lambda: lake.pool_update(w, "trips", "fare = 0", "id = 6"))
    child = bump(lambda: lake.create_pool("c", parent=pid))
    assert last_event(lake)["parent_pool"] == pid
    bump(lambda: lake.discard_pool(child))
    other = lake.create_pool("o")
    lake.append("trips", make_trips(1, seed=3, start_id=20_001))
    lake.pool_write(
        lake.session("w2", role="writer", pool_id=other),
        "trips",
        make_trips(1, seed=4, start_id=30_001),
    )
    bump(lambda: lake.rebase_pool(other))
    bump(lambda: lake.merge_pool(other))
    assert last_event(lake)["kind"] == "merge"


@pytest.mark.ducklake
def test_impact_of_merge_marks_main_stale_and_pools_pinned(lake):
    qm = lake.run(lake.session("m"), Q_TRIPS).provenance.query_id
    p2 = lake.create_pool("bystander")
    qp = lake.run(lake.session("pr", pool_id=p2), Q_TRIPS).provenance.query_id
    p1 = lake.create_pool("change")
    lake.pool_delete(lake.session("w", role="writer", pool_id=p1), "trips", "id <= 10")
    lake.merge_pool(p1)
    ev = last_event(lake)["event_id"]
    imp = lake.provenance().impact(ev)
    assert qm in imp["stale"]
    assert qp in imp["pinned"] and qp not in imp["stale"]


# ---------- rebuild and export ----------


def test_graph_rebuilds_identically_from_logs(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s")
    seed(e)
    e.run(e.session("a"), Q_TRIPS)
    e.run(e.session("b"), Q_TRIPS)
    e.append("trips", make_trips(5, seed=6, start_id=N_TRIPS + 1))
    e.run(e.session("c"), Q_TRIPS)
    g1 = e.provenance()
    nodes, edges = g1.node_set(), g1.edge_set()
    e.close()
    e2 = AgentEngine(CountingBackend(), state_dir=tmp_path / "s")  # graph comes from the logs only
    g2 = e2.provenance()
    assert g2.node_set() == nodes and g2.edge_set() == edges
    e2.close()


def test_export_matches_api_via_recursive_cte(engine, tmp_path):
    import duckdb  # bench/test code may use duckdb directly

    q1 = engine.run(engine.session("a"), Q_TRIPS).provenance.query_id
    engine.run(engine.session("b"), Q_TRIPS)
    engine.run(engine.session("c"), Q_BIG)
    engine.append("trips", make_trips(5, seed=7, start_id=N_TRIPS + 1))
    ev = last_event(engine)["event_id"]
    paths = engine.provenance().export(tmp_path / "g")
    con = duckdb.connect()
    stale = {
        r[0]
        for r in con.execute(
            f"""
            WITH RECURSIVE
              edges AS (SELECT * FROM read_parquet('{paths["edges"]}')),
              old AS (SELECT src AS snap FROM edges WHERE kind = 'next' AND event_id = ?),
              hit(q) AS (
                SELECT e.src FROM edges e JOIN old ON e.dst = old.snap WHERE e.kind = 'read'
                UNION
                SELECT e.src FROM edges e JOIN hit ON e.dst = hit.q WHERE e.kind = 'served_from'
              )
            SELECT q FROM hit
            """,
            [ev],
        ).fetchall()
    }
    assert q1 in stale
    assert stale == set(engine.provenance().impact(ev)["stale"])
