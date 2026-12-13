"""Phase 5 acceptance tests: pinned pools v2 on the DuckLake backend.

Contract: docs/history/phase5_plan.md "Pools v2 contract" and docs/DECISIONS.md "Phase 5 contracts".
Ground truth for pool reads = an independent copy of the table with the same ops applied.
"""

from __future__ import annotations

import pyarrow as pa
import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError

pytestmark = pytest.mark.ducklake

N = 5_000
COUNT = "SELECT count(*) AS n FROM trips"
SUMF = "SELECT round(sum(fare), 6) AS f FROM trips"


def val(r, col="n"):
    return r.table.column(col)[0].as_py()


@pytest.fixture
def lake(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    yield e
    e.close()


def writer(e, pid, agent="w"):
    return e.session(agent, role="writer", pool_id=pid)


# ---------- the backend still honours the base protocol ----------


def test_ducklake_backend_runs_engine_basics(lake):
    s = lake.session("a")
    assert val(lake.run(s, COUNT)) == N
    assert lake.run(lake.session("b"), COUNT).outcome == "cache_hit"
    lake.append("trips", make_trips(10, seed=2, start_id=N + 1))
    assert val(lake.run(s, COUNT)) == N + 10  # snapshot bump invalidates the cache


# ---------- pinning ----------


def test_pool_is_pinned_to_its_base_snapshot(lake):
    pid = lake.create_pool("p")
    lake.append("trips", make_trips(100, seed=3, start_id=N + 1))  # main moves on
    assert val(lake.run(lake.session("m"), COUNT)) == N + 100
    assert val(lake.run(lake.session("r", pool_id=pid), COUNT)) == N  # pool does not see it


def test_create_pool_is_metadata_only(lake, tmp_path):
    def data_bytes():
        return sum(p.stat().st_size for p in (tmp_path / "lake").rglob("*.parquet"))

    before = data_bytes()
    for i in range(5):
        lake.create_pool(f"p{i}")
    assert data_bytes() == before


# ---------- writes: append, delete, update ----------


def test_append_delete_update_match_ground_truth(lake):
    pid = lake.create_pool("p")
    w = writer(lake, pid)
    lake.pool_write(w, "trips", make_trips(20, seed=4, start_id=N + 1))
    assert lake.pool_delete(w, "trips", "city = 'sf' AND fare > 20") > 0
    assert lake.pool_update(w, "trips", "fare = fare * 2", "city = 'nyc'") > 0

    truth = pa.concat_tables(
        [make_trips(N, seed=1, start_id=1), make_trips(20, seed=4, start_id=N + 1)]
    )
    rows = [r for r in truth.to_pylist() if not (r["city"] == "sf" and r["fare"] > 20)]
    for r in rows:
        if r["city"] == "nyc":
            r["fare"] = r["fare"] * 2
    expect_n, expect_f = len(rows), round(sum(r["fare"] for r in rows), 6)
    assert val(lake.run(w, COUNT)) == expect_n
    assert val(lake.run(w, SUMF), "f") == pytest.approx(expect_f, rel=1e-9)
    m = lake.session("m")
    assert val(lake.run(m, COUNT)) == N  # main untouched


def test_pool_write_predicates_are_safety_checked(lake):
    w = writer(lake, lake.create_pool("p"))
    for bad in ["1=1; DROP TABLE trips", "id IN (SELECT * FROM read_csv('x'))"]:
        with pytest.raises(UkaiError) as ei:
            lake.pool_delete(w, "trips", bad)
        assert ei.value.code in ("forbidden_statement", "sql_error")


def test_pool_cache_follows_pool_writes(lake):
    pid = lake.create_pool("p")
    w = writer(lake, pid)
    assert val(lake.run(w, COUNT)) == N
    lake.pool_delete(w, "trips", "id <= 10")
    r = lake.run(w, COUNT)
    assert r.outcome == "executed" and val(r) == N - 10


# ---------- diff, merge, rebase ----------


def test_diff_pool(lake):
    pid = lake.create_pool("p")
    w = writer(lake, pid)
    lake.pool_write(w, "trips", make_trips(3, seed=5, start_id=N + 1))
    lake.pool_delete(w, "trips", "id <= 2")
    d = lake.diff_pool(pid, "trips")
    assert d["added"].num_rows == 3 and d["removed"].num_rows == 2
    assert sorted(d["removed"].column("id").to_pylist()) == [1, 2]


def test_merge_applies_changes_atomically(lake):
    pid = lake.create_pool("p")
    w = writer(lake, pid)
    lake.pool_write(w, "trips", make_trips(7, seed=6, start_id=N + 1))
    lake.pool_delete(w, "trips", "id <= 3")
    m = lake.session("m")
    before = lake.run(m, COUNT)
    out = lake.merge_pool(pid)
    assert out["tables"] == {"trips": {"added": 7, "removed": 3}}
    after = lake.run(m, COUNT)
    assert after.outcome == "executed" and val(after) == N + 4  # snapshot bumped
    assert after.provenance.snapshot_ids["trips"] != before.provenance.snapshot_ids["trips"]
    assert pid not in lake.backend.pools()  # merged pools are closed


def test_merge_conflict_when_main_changed(lake):
    pid = lake.create_pool("p")
    lake.pool_write(writer(lake, pid), "trips", make_trips(1, seed=7, start_id=N + 1))
    lake.append("trips", make_trips(1, seed=8, start_id=N + 2))  # main moved after pinning
    with pytest.raises(UkaiError) as ei:
        lake.merge_pool(pid)
    assert ei.value.code == "merge_conflict"
    assert val(lake.run(lake.session("m"), COUNT)) == N + 1  # nothing applied
    lake.rebase_pool(pid)  # re-pin to current main, keep the pool's own changes
    assert val(lake.run(lake.session("r", pool_id=pid), COUNT)) == N + 2
    lake.merge_pool(pid)
    assert val(lake.run(lake.session("m2"), COUNT)) == N + 2


# ---------- nesting, compare, gc ----------


def test_nested_pool_sees_parent_state_at_creation(lake):
    parent = lake.create_pool("parent")
    lake.pool_delete(writer(lake, parent), "trips", "id <= 100")
    child = lake.create_pool("child", parent=parent)
    lake.pool_delete(writer(lake, parent, "w2"), "trips", "id <= 200")  # parent moves on
    lake.pool_write(writer(lake, child, "w3"), "trips", make_trips(5, seed=9, start_id=N + 1))
    assert val(lake.run(lake.session("c", pool_id=child), COUNT)) == N - 100 + 5
    assert val(lake.run(lake.session("p", pool_id=parent), COUNT)) == N - 200


def test_compare_across_pools(lake):
    p1, p2 = lake.create_pool("a"), lake.create_pool("b")
    lake.pool_delete(writer(lake, p1), "trips", "id <= 10")
    lake.pool_write(writer(lake, p2, "w2"), "trips", make_trips(4, seed=10, start_id=N + 1))
    t = lake.compare(lake.session("cmp"), COUNT, [None, p1, p2])
    got = {r["pool"]: r["n"] for r in t.to_pylist()}
    assert got == {"main": N, p1: N - 10, p2: N + 4}


def test_gc_discards_expired_pools(tmp_path):
    clock = [1000.0]
    e = AgentEngine(
        DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "s", clock=lambda: clock[0]
    )
    e.load_table("trips", make_trips(100, seed=1, start_id=1))
    keep = e.create_pool("keep")
    tmp = e.create_pool("tmp", ttl_s=60)
    clock[0] += 61
    assert e.gc() == [tmp]
    assert set(e.backend.pools()) == {keep}
    e.close()


def test_internal_registry_is_not_readable(lake):
    lake.create_pool("p")
    with pytest.raises(UkaiError) as ei:
        lake.run(lake.session("m"), "SELECT * FROM ukai.pools")
    assert ei.value.code == "forbidden_statement"
