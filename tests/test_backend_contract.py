import threading
import time

import pytest

from ukaidb.backend.base import Backend, Interrupted, Plan
from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.synthetic import make_big, make_trips

from .conftest import RUNAWAY


@pytest.fixture
def b():
    be = DuckDBBackend()
    be.load_table("trips", make_trips(10_000))
    be.load_table("big", make_big(1_000_000))
    yield be
    be.close()


def test_is_backend(b):
    assert isinstance(b, Backend)
    assert set(b.tables()) == {"trips", "big"}


def test_explain_sums_scan_nodes(b):
    p = b.explain("SELECT sum(fare) FROM trips")
    assert isinstance(p, Plan)
    assert [n.table for n in p.scan_nodes] == ["trips"]
    assert p.est_rows == 10_000
    p2 = b.explain("SELECT count(*) FROM trips t1 JOIN trips t2 ON t1.id = t2.id")
    assert len(p2.scan_nodes) == 2 and p2.est_rows == sum(n.est_rows for n in p2.scan_nodes)
    assert b.explain("SELECT id AS k, fare FROM trips").output_columns == ("k", "fare")


def test_actual_scan_rows(b):
    b.open_session("s")
    r = b.execute("s", "SELECT sum(fare) FROM trips")
    assert r.actual_scan_rows == 10_000
    assert r.table.num_rows == 1


def test_params(b):
    b.open_session("s")
    r = b.execute("s", "SELECT count(*) AS n FROM trips WHERE city = ?", ["nyc"])
    assert 0 < r.table.column("n")[0].as_py() < 10_000


def test_snapshot_ids_change_on_write_and_are_unique_across_dbs(b):
    s1 = b.snapshot_id("trips")
    b.append("trips", make_trips(5, start_id=10_000))
    s2 = b.snapshot_id("trips")
    assert s1 != s2
    other = DuckDBBackend()
    other.load_table("trips", make_trips(10_000))
    assert other.snapshot_id("trips") not in {s1, s2}
    other.close()


def test_snapshot_ids_persist_with_file(tmp_path):
    path = str(tmp_path / "db.duckdb")
    a = DuckDBBackend(path)
    a.load_table("trips", make_trips(100))
    sid = a.snapshot_id("trips")
    a.close()
    a2 = DuckDBBackend(path)
    assert a2.snapshot_id("trips") == sid
    a2.close()


def test_interrupt_isolated_to_one_session(b):
    b.open_session("a")
    b.open_session("b")
    err: list = []

    def runaway():
        try:
            b.execute("a", RUNAWAY)
        except Interrupted as e:
            err.append(e)

    t = threading.Thread(target=runaway)
    t.start()
    time.sleep(0.3)
    r = b.execute("b", "SELECT count(*) AS n FROM trips")  # concurrent, while a runs
    assert r.table.column("n")[0].as_py() == 10_000
    b.interrupt("a")
    t.join(10)
    assert not t.is_alive() and len(err) == 1
    assert b.execute("b", "SELECT 1 AS one").table.column("one")[0].as_py() == 1
    b.interrupt("a")  # idle: no-op
    b.interrupt("nope")  # unknown: no-op
