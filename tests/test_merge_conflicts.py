"""Phase 8A acceptance tests: row-level merge conflicts (adapted from PG19 conflict detection).

Contract: docs/history/phase8_plan.md "8A" and docs/DECISIONS.md "Phase 8 contracts".
`outside()` simulates a writer that bypasses the engine (so engine snapshot tokens do not move);
it is the only place a test touches the backend's connection directly.
"""

from __future__ import annotations

import json

import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.server.mcp import UkaiTools

pytestmark = pytest.mark.ducklake

N = 2_000
COUNT = "SELECT count(*) AS n FROM trips"


def val(r, col="n"):
    return r.table.column(col)[0].as_py()


@pytest.fixture
def lake(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    yield e
    e.close()


def outside(e, sql):
    """A write to main that bypasses the engine; `{t}` is the main trips table."""
    be = e.backend
    with be._admin:
        be._con.execute(sql.replace("{t}", "lake.data.trips"))


def w(e, pid):
    return e.session("w", role="writer", pool_id=pid)


def fare(e, id_):
    r = e.run(e.session("chk"), f"SELECT fare FROM trips WHERE id = {id_}")
    return r.table.column("fare").to_pylist()


def conflict(fn):
    with pytest.raises(UkaiError) as ei:
        fn()
    assert ei.value.code == "merge_conflict"
    d = ei.value.details
    assert d is not None and set(d) >= {"moved_tables", "conflicts", "rows"}
    assert ei.value.to_dict()["details"] == d
    return d


# ---------- classification at merge (main tokens unchanged: outside writers) ----------


def test_outside_update_of_a_row_the_pool_deleted_is_update_differs(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    outside(lake, "UPDATE {t} SET fare = 123.0 WHERE id = 2")
    n_events = len(lake.read_events())
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["conflicts"] == {"update_differs": 1}
    assert d["moved_tables"] == []
    assert d["rows"] == [
        {
            "table": "trips",
            "rid": d["rows"][0]["rid"],
            "type": "update_differs",
            "pool_op": "delete",
        }
    ]
    assert fare(lake, 2) == [123.0]  # main's update survives
    assert val(lake.run(lake.session("m"), COUNT)) == N  # nothing applied
    assert pid in lake.backend.pools()  # the pool is still open
    assert len(lake.read_events()) == n_events  # a failed merge writes no event


def test_outside_update_of_a_row_the_pool_updated_is_update_differs(lake):
    pid = lake.create_pool("p")
    lake.pool_update(w(lake, pid), "trips", "fare = 0", "id = 5")
    outside(lake, "UPDATE {t} SET fare = 77.0 WHERE id = 5")
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["conflicts"] == {"update_differs": 1}
    assert d["rows"][0]["pool_op"] == "update"
    assert fare(lake, 5) == [77.0]


def test_outside_delete_of_a_row_the_pool_updated_is_update_deleted(lake):
    pid = lake.create_pool("p")
    lake.pool_update(w(lake, pid), "trips", "fare = 0", "id = 6")
    outside(lake, "DELETE FROM {t} WHERE id = 6")
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["conflicts"] == {"update_deleted": 1}
    assert fare(lake, 6) == []  # the pool's updated row was not resurrected


def test_delete_missing_aborts_by_default_and_can_be_skipped(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    outside(lake, "DELETE FROM {t} WHERE id = 2")
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["conflicts"] == {"delete_missing": 1}
    out = lake.merge_pool(pid, on_conflict="skip_delete_missing")
    assert out["tables"]["trips"] == {"added": 0, "removed": 2}
    assert val(lake.run(lake.session("m"), COUNT)) == N - 3
    ev = lake.read_events()[-1]
    assert ev["kind"] == "merge"
    details = ev["details"] if isinstance(ev["details"], dict) else json.loads(ev["details"])
    assert details["skipped"] == {"delete_missing": 1}


def test_skip_policy_never_skips_other_types(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    outside(lake, "UPDATE {t} SET fare = 1.5 WHERE id = 1")
    outside(lake, "DELETE FROM {t} WHERE id = 2")
    d = conflict(lambda: lake.merge_pool(pid, on_conflict="skip_delete_missing"))
    assert d["conflicts"] == {"update_differs": 1, "delete_missing": 1}


def test_untouched_rows_merge_as_before(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    lake.pool_update(w(lake, pid), "trips", "fare = 0", "id = 4")
    outside(lake, "UPDATE {t} SET fare = 9.0 WHERE id = 500")  # a row the pool didn't touch
    out = lake.merge_pool(pid)
    assert out["tables"]["trips"] == {"added": 1, "removed": 4}
    assert fare(lake, 500) == [9.0] and fare(lake, 4) == [0.0]


def test_null_columns_compare_equal(lake):
    outside(lake, "UPDATE {t} SET fare = NULL WHERE id = 7")  # before pinning
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id = 7")
    lake.merge_pool(pid)  # unchanged NULL row: no conflict
    assert fare(lake, 7) == []


# ---------- rebase (main moved through the engine) ----------


def test_rebase_classifies_rows(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    lake.append("trips", make_trips(5, seed=2, start_id=N + 1))  # tracked: tokens move
    outside(lake, "UPDATE {t} SET fare = 4.25 WHERE id = 3")
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["moved_tables"] == ["trips"]
    d = conflict(lambda: lake.rebase_pool(pid))
    assert d["conflicts"] == {"update_differs": 1}
    assert val(lake.run(lake.session("r", pool_id=pid), COUNT)) == N - 3  # still pinned


def test_row_updated_by_another_pools_merge_reads_as_delete_missing(lake):
    """Engine merges rewrite updated rows (new rowids), so update-vs-delete shows as
    delete_missing; this is why abort is the default."""
    a = lake.create_pool("a")
    b = lake.create_pool("b")
    lake.pool_update(w(lake, a), "trips", "fare = 0", "id = 8")
    lake.pool_delete(w(lake, b), "trips", "id = 8")
    lake.merge_pool(a)
    d = conflict(lambda: lake.rebase_pool(b))
    assert d["conflicts"] == {"delete_missing": 1}


def test_table_replaced_since_pinning(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    lake.load_table("trips", make_trips(N, seed=9, start_id=1))  # replaces main's table
    d = conflict(lambda: lake.rebase_pool(pid))
    assert d["conflicts"].get("table_replaced", 0) >= 1


def test_rows_listing_is_capped(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 50")
    outside(lake, "UPDATE {t} SET fare = fare + 1 WHERE id <= 50")
    d = conflict(lambda: lake.merge_pool(pid))
    assert d["conflicts"] == {"update_differs": 50} and len(d["rows"]) == 20


# ---------- check_pool ----------


def test_check_pool_reports_without_changing_anything(lake):
    pid = lake.create_pool("p")
    lake.pool_delete(w(lake, pid), "trips", "id <= 3")
    assert lake.check_pool(pid) == {
        "mergeable": True,
        "rebase_ok": True,
        "moved_tables": [],
        "conflicts": {},
        "rows": [],
    }
    outside(lake, "DELETE FROM {t} WHERE id = 2")
    n_events = len(lake.read_events())
    rep = lake.check_pool(pid)
    assert rep["mergeable"] is False and rep["rebase_ok"] is False
    assert rep["conflicts"] == {"delete_missing": 1}
    ok = lake.check_pool(pid, on_conflict="skip_delete_missing")
    assert ok["mergeable"] is True and ok["rebase_ok"] is True
    assert len(lake.read_events()) == n_events
    assert val(lake.run(lake.session("r", pool_id=pid), COUNT)) == N - 3
    lake.append("trips", make_trips(1, seed=3, start_id=N + 1))
    moved = lake.check_pool(pid, on_conflict="skip_delete_missing")
    assert moved["moved_tables"] == ["trips"] and moved["rebase_ok"] is True
    assert moved["mergeable"] is False


def test_unknown_policy_is_rejected(lake):
    pid = lake.create_pool("p")
    with pytest.raises((UkaiError, ValueError)):
        lake.merge_pool(pid, on_conflict="last_writer_wins")


# ---------- MCP ----------


def test_mcp_merge_conflict_details_and_rebase_tool(lake):
    t = UkaiTools(lake, agent_id="claude")
    pid = t.create_pool("p")["pool_id"]
    t.pool_write(pid, "trips", op="delete", where="id <= 3")
    outside(lake, "DELETE FROM {t} WHERE id = 1")
    out = t.merge_pool(pid)
    assert out["status"] == "error" and out["error"]["code"] == "merge_conflict"
    assert out["error"]["details"]["conflicts"] == {"delete_missing": 1}
    rep = t.check_pool(pid)
    assert rep["status"] == "ok" and rep["conflicts"] == {"delete_missing": 1}
    lake.append("trips", make_trips(1, seed=4, start_id=N + 1))
    assert t.rebase_pool(pid, on_conflict="skip_delete_missing")["status"] == "ok"
    assert t.merge_pool(pid)["status"] == "ok"
    other = UkaiTools(lake, agent_id="other")
    pid2 = t.create_pool("q")["pool_id"]
    for call in (other.rebase_pool, other.check_pool):
        r = call(pid2)
        assert r["status"] == "error" and r["error"]["code"] == "forbidden_statement"
    other.close()
    t.close()
