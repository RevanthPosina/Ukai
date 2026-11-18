"""Builder tests for DuckLakeBackend beyond the lead's acceptance tests: persistence, lock-down,
nesting, rebase conflicts, and validation of pool SQL fragments."""

from __future__ import annotations

import pytest

from ukaidb.backend.base import Backend
from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError

pytestmark = pytest.mark.ducklake

N = 2_000
COUNT = "SELECT count(*) AS n FROM trips"


def n(r):
    return r.table.column("n")[0].as_py()


@pytest.fixture
def eng(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    yield e
    e.close()


def w(e, pid, agent="w"):
    return e.session(agent, role="writer", pool_id=pid)


def test_is_a_backend(eng):
    assert isinstance(eng.backend, Backend)


def test_state_persists_across_reopen(tmp_path):
    root = tmp_path / "lake"
    e = AgentEngine(DuckLakeBackend(root), state_dir=tmp_path / "s1")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    pid = e.create_pool("p")
    e.pool_delete(w(e, pid), "trips", "id <= 5")
    main_snap = e.backend.snapshot_id("trips")
    pool_snap = e.backend.snapshot_id("trips", pid)
    e.close()
    e2 = AgentEngine(DuckLakeBackend(root), state_dir=tmp_path / "s2")
    assert e2.backend.snapshot_id("trips") == main_snap
    assert e2.backend.snapshot_id("trips", pid) == pool_snap
    assert n(e2.run(e2.session("r", pool_id=pid), COUNT)) == N - 5
    assert n(e2.run(e2.session("m"), COUNT)) == N
    e2.close()


def test_lockdown_keeps_lake_working_but_blocks_files(eng, tmp_path):
    # the engine already locked the backend down; lake reads, writes and merges still work
    pid = eng.create_pool("p")
    eng.pool_write(w(eng, pid), "trips", make_trips(2000, seed=3, start_id=N + 1))  # > inline limit
    eng.merge_pool(pid)
    assert n(eng.run(eng.session("m"), COUNT)) == N + 2000
    secret = tmp_path / "secret.csv"
    secret.write_text("a\n1\n")
    with pytest.raises(Exception, match="disabled by configuration|Permission"):
        eng.backend._con.execute(f"SELECT * FROM read_csv('{secret}')")
    with pytest.raises(Exception, match="disabled by configuration|Permission"):
        eng.backend._con.execute(f"ATTACH '{tmp_path / 'x.db'}' AS x")


def test_agents_cannot_reach_lake_internals(eng):
    pid = eng.create_pool("p")
    for s, sql in [
        (eng.session("a"), "SELECT * FROM ducklake_snapshots('lake')"),
        (eng.session("a"), "SELECT * FROM __ukai_snapshots"),
        (eng.session("a"), "SELECT * FROM lake.main.trips"),
        (eng.session("b", pool_id=pid), "SELECT * FROM main.trips"),
        (eng.session("b", pool_id=pid), "SELECT * FROM trips AT (VERSION => 1)"),
    ]:
        with pytest.raises(UkaiError) as ei:
            eng.run(s, sql)
        assert ei.value.code == "forbidden_statement", sql


def test_nested_two_levels_and_discarded_parent(eng):
    p1 = eng.create_pool("p1")
    eng.pool_delete(w(eng, p1), "trips", "id <= 10")
    eng.pool_write(w(eng, p1, "w1"), "trips", make_trips(4, seed=2, start_id=N + 1))
    p2 = eng.create_pool("p2", parent=p1)
    # p2 deletes a row that p1 appended (delta layer) and one base row
    assert eng.pool_delete(w(eng, p2, "w2"), "trips", f"id = {N + 1} OR id = 11") == 2
    p3 = eng.create_pool("p3", parent=p2)
    assert eng.pool_update(w(eng, p3, "w3"), "trips", "fare = 1000", "id = 12") == 1
    s3 = eng.session("r3", pool_id=p3)
    assert n(eng.run(s3, COUNT)) == N - 10 + 4 - 2
    assert n(eng.run(eng.session("r2", pool_id=p2), COUNT)) == N - 10 + 4 - 2
    assert n(eng.run(eng.session("r1", pool_id=p1), COUNT)) == N - 10 + 4
    assert eng.backend.table_rows("trips", p3) == N - 8
    top = eng.run(s3, "SELECT fare FROM trips WHERE id = 12")
    assert top.table.column("fare")[0].as_py() == 1000
    d = eng.diff_pool(p3, "trips")
    assert d["added"].num_rows == 1 and d["removed"].num_rows == 1
    eng.discard_pool(p1)  # the children keep reading the parent's pinned state
    eng.discard_pool(p2)
    assert n(eng.run(eng.session("r3b", pool_id=p3), COUNT)) == N - 8
    with pytest.raises(UkaiError):
        eng.merge_pool(p3)  # nested merge is not supported


def test_update_of_delta_rows_and_delete_of_delta_rows(eng):
    pid = eng.create_pool("p")
    s = w(eng, pid)
    eng.pool_write(s, "trips", make_trips(10, seed=5, start_id=N + 1))
    assert eng.pool_update(s, "trips", "city = 'zz', fare = fare + 1", f"id > {N}") == 10
    assert n(eng.run(s, "SELECT count(*) AS n FROM trips WHERE city = 'zz'")) == 10
    assert eng.pool_delete(s, "trips", "city = 'zz' AND id % 2 = 0") == 5
    assert n(eng.run(s, COUNT)) == N + 5
    d = eng.diff_pool(pid, "trips")
    assert d["added"].num_rows == 5 and d["removed"].num_rows == 0


def test_rebase_conflicts_when_deleted_row_vanishes_from_main(eng):
    pid = eng.create_pool("p")
    eng.pool_delete(w(eng, pid), "trips", "id = 7")
    eng.backend.load_table("trips", make_trips(N, seed=9, start_id=1))  # main replaced
    with pytest.raises(UkaiError) as ei:
        eng.rebase_pool(pid)
    assert ei.value.code == "merge_conflict"


def test_merge_is_all_or_nothing(eng):
    eng.load_table("other", make_trips(50, seed=4, start_id=1))
    pid = eng.create_pool("p")
    s = w(eng, pid)
    eng.pool_delete(s, "trips", "id <= 3")
    eng.pool_delete(s, "other", "id <= 3")
    eng.append("other", make_trips(1, seed=6, start_id=500))  # conflicts on `other` only
    with pytest.raises(UkaiError) as ei:
        eng.merge_pool(pid)
    assert ei.value.code == "merge_conflict"
    assert n(eng.run(eng.session("m"), COUNT)) == N  # trips untouched too
    assert pid in eng.backend.pools()


def test_pool_does_not_see_tables_created_later(eng):
    pid = eng.create_pool("p")
    eng.load_table("later", make_trips(5, seed=1))
    with pytest.raises(UkaiError):
        eng.run(eng.session("r", pool_id=pid), "SELECT count(*) FROM later")
    eng.rebase_pool(pid)
    assert n(eng.run(eng.session("r2", pool_id=pid), "SELECT count(*) AS n FROM later")) == 5


@pytest.mark.parametrize(
    "where",
    [
        "id IN (SELECT id FROM trips)",
        "id = 1 -- x",
        "1=1) UNION SELECT (1",
        "random() > read_csv('x')",
    ],
)
def test_pool_delete_rejects_unsafe_predicates(eng, where):
    s = w(eng, eng.create_pool("p"))
    with pytest.raises(UkaiError):
        eng.pool_delete(s, "trips", where)


@pytest.mark.parametrize(
    "assign",
    ["fare = (SELECT 1)", "fare = 1, (2", "1 = 2", "nope = 1", "fare = 1; DROP TABLE trips"],
)
def test_pool_update_rejects_unsafe_assignments(eng, assign):
    s = w(eng, eng.create_pool("p"))
    with pytest.raises(UkaiError):
        eng.pool_update(s, "trips", assign, "true")
    assert n(eng.run(s, COUNT)) == N


def test_ttl_survives_until_deadline_and_discard_is_idempotent(tmp_path):
    clock = [0.0]
    e = AgentEngine(
        DuckLakeBackend(tmp_path / "l"), state_dir=tmp_path / "s", clock=lambda: clock[0]
    )
    e.load_table("trips", make_trips(10, seed=1, start_id=1))
    p = e.create_pool("p", ttl_s=10)
    clock[0] = 9
    assert e.gc() == []
    clock[0] = 10
    assert e.gc() == [p]
    e.discard_pool(p)  # already gone: no error
    e.close()
