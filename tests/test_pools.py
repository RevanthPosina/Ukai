from concurrent.futures import ThreadPoolExecutor

import pytest

from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.errors import UkaiError

from .conftest import N_TRIPS

COUNT = "SELECT count(*) AS n FROM trips"


def n(r):
    return r.table.column("n")[0].as_py()


def test_pool_write_isolated_from_main(engine):
    pid = engine.create_pool("scratch")
    w = engine.session("a1", role="writer", pool_id=pid)
    main = engine.session("a2")
    base_snap = engine.run(main, COUNT).provenance.snapshot_ids["trips"]
    engine.pool_write(w, "trips", make_trips(25, start_id=10**6))
    r_pool = engine.run(w, COUNT)
    r_main = engine.run(main, COUNT)
    assert n(r_pool) == N_TRIPS + 25
    assert n(r_main) == N_TRIPS
    assert r_main.outcome == "cache_hit"  # main snapshot untouched
    assert r_main.provenance.snapshot_ids["trips"] == base_snap
    assert r_pool.provenance.pool_id == pid and r_main.provenance.pool_id is None


def test_two_pools_concurrent_writes_no_interference(engine):
    p1, p2 = engine.create_pool("p1"), engine.create_pool("p2")
    w1 = engine.session("a1", role="writer", pool_id=p1)
    w2 = engine.session("a2", role="writer", pool_id=p2)

    def write(args):
        s, k = args
        for i in range(5):
            engine.pool_write(s, "trips", make_trips(k, seed=i, start_id=10**6 + 1000 * i))

    with ThreadPoolExecutor(2) as ex:
        list(ex.map(write, [(w1, 3), (w2, 7)]))
    assert n(engine.run(w1, COUNT)) == N_TRIPS + 15
    assert n(engine.run(w2, COUNT)) == N_TRIPS + 35


def test_pool_cache_invalidates_on_pool_write(engine):
    pid = engine.create_pool("p")
    w = engine.session("a1", role="writer", pool_id=pid)
    assert n(engine.run(w, COUNT)) == N_TRIPS
    engine.pool_write(w, "trips", make_trips(4, start_id=10**6))
    r = engine.run(w, COUNT)
    assert r.outcome == "executed" and n(r) == N_TRIPS + 4


def test_reader_cannot_write_and_main_cannot_pool_write(engine):
    pid = engine.create_pool("p")
    with pytest.raises(UkaiError):
        engine.pool_write(engine.session("r", pool_id=pid), "trips", make_trips(1))
    with pytest.raises(UkaiError):
        engine.pool_write(engine.session("w", role="writer"), "trips", make_trips(1))


def test_discard_pool(engine):
    pid = engine.create_pool("p")
    w = engine.session("a1", role="writer", pool_id=pid)
    engine.pool_write(w, "trips", make_trips(4, start_id=10**6))
    engine.discard_pool(pid)
    with pytest.raises(UkaiError) as ei:
        engine.run(w, COUNT)
    assert ei.value.code == "unknown_pool"
    assert n(engine.run(engine.session("m"), COUNT)) == N_TRIPS


def test_pool_session_cannot_read_other_pool(engine):
    p1, p2 = engine.create_pool("p1"), engine.create_pool("p2")
    s = engine.session("a1", pool_id=p1)
    with pytest.raises(UkaiError) as ei:
        engine.run(s, f"SELECT * FROM pool_{p2}.trips")
    assert ei.value.code == "forbidden_statement"
