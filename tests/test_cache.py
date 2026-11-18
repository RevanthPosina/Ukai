from ukaidb.bench.synthetic import make_big, make_trips
from ukaidb.engine.api import AgentEngine

from .conftest import N_TRIPS, FakeClock, fresh, seed

QUERIES = [
    "SELECT city, count(*) AS n, round(sum(fare), 2) AS f FROM trips GROUP BY city ORDER BY city",
    "SELECT count(*) AS n FROM trips WHERE fare > 50",
    "SELECT day, avg(miles) AS m FROM trips WHERE city IN ('sf', 'nyc') GROUP BY day ORDER BY day",
    "SELECT id, fare FROM trips ORDER BY fare DESC, id LIMIT 7",
    "SELECT max(id) AS mx, min(id) AS mn FROM trips",
    "WITH c AS (SELECT city, fare FROM trips WHERE day < 10) "
    "SELECT city, max(fare) AS m FROM c GROUP BY city ORDER BY city",
]


def test_cache_equals_fresh_across_snapshot_bumps(engine, backend):
    s = engine.session("a1")
    for bump in range(3):
        for q in QUERIES:
            r1 = engine.run(s, q)
            r2 = engine.run(s, q)
            truth = fresh(backend, q)
            assert r1.table.equals(truth), (bump, q)
            assert r2.table.equals(truth), (bump, q)
            assert r1.outcome == "executed"
            assert r2.outcome == "cache_hit"
            assert r2.provenance.snapshot_ids == r1.provenance.snapshot_ids
        engine.append("trips", make_trips(1000, seed=100 + bump, start_id=N_TRIPS + 1000 * bump))


def test_equivalent_sql_hits_cache(engine):
    s = engine.session("a1")
    engine.run(s, "SELECT count(*) AS n FROM trips WHERE day > 3 AND city = 'sf'")
    r = engine.run(s, "select COUNT(*) as n from trips where city='sf' and day>3")
    assert r.outcome == "cache_hit"


def test_cache_shared_across_agents(engine):
    q = "SELECT count(*) AS n FROM trips"
    engine.run(engine.session("a1"), q)
    assert engine.run(engine.session("a2"), q).outcome == "cache_hit"


def test_unrelated_table_write_keeps_cache(engine):
    q = "SELECT count(*) AS n FROM trips"
    s = engine.session("a1")
    engine.run(s, q)
    engine.append("big", make_big(3))
    assert engine.run(s, q).outcome == "cache_hit"


def test_nondeterministic_never_cached(engine):
    s = engine.session("a1")
    engine.run(s, "SELECT random() AS r")
    assert engine.run(s, "SELECT random() AS r").outcome == "executed"


def test_ttl_expiry(backend, tmp_path):
    clk = FakeClock()
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_ttl_s=10, clock=clk)
    seed(e)
    s = e.session("a1")
    q = "SELECT count(*) AS n FROM trips"
    e.run(s, q)
    clk.advance(5)
    assert e.run(s, q).outcome == "cache_hit"
    clk.advance(6)
    assert e.run(s, q).outcome == "executed"
    e.close()


def test_size_bound_evicts(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_max_bytes=600_000)
    seed(e)
    s = e.session("a1")
    for d in range(1, 8):  # each result ~ several hundred KB
        e.run(s, f"SELECT id, fare FROM trips WHERE day >= {d} ORDER BY id")
    st = e.stats()
    assert st["cache_bytes"] <= 600_000
    assert st["cache_entries"] < 7
    e.close()


def test_cache_disabled(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_enabled=False)
    seed(e)
    s = e.session("a1")
    e.run(s, "SELECT 1 AS x")
    assert e.run(s, "SELECT 1 AS x").outcome == "executed"
    e.close()
