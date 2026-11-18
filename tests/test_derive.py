"""Phase 4 acceptance tests: derivation cache ("project" rule only, as measured in the replay).

A cache miss may be answered from a cached result C with the same FROM/WHERE/GROUP BY/HAVING
(canonical), the same snapshot ids and pool, when Q's columns are a subset of C's (renames
allowed) and ORDER BY/LIMIT are compatible. Contract: docs/DECISIONS.md "Phase 4 contracts".
Every derived result must equal fresh execution.
"""

from __future__ import annotations

import json

import pyarrow as pa
import pytest

from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine

from .conftest import N_TRIPS, fresh, seed

BY_CITY = "SELECT city, count(*) AS n, sum(fare) AS f FROM trips GROUP BY city"
TOP10 = "SELECT id, fare FROM trips ORDER BY fare DESC, id LIMIT 10"


def run2(engine, first, second, s=None):
    s = s or engine.session("a1")
    engine.run(s, first)
    return engine.run(s, second)


@pytest.mark.parametrize(
    "cached, query",
    [
        # rename only, positional GROUP BY
        (BY_CITY, "SELECT city AS c, count(*) AS cnt, sum(fare) AS total FROM trips GROUP BY 1"),
        # column subset, reordered, with a new ORDER BY on selected columns
        (BY_CITY, "SELECT sum(fare) AS f, city FROM trips GROUP BY city ORDER BY f DESC"),
        # LIMIT prefix on the same total order
        (TOP10, "SELECT id, fare FROM trips ORDER BY fare DESC, id LIMIT 3"),
        # date-part synonym in the select list and group key
        (
            "SELECT extract(hour FROM ts) AS h, count(*) AS n FROM tsx GROUP BY 1",
            "SELECT hour(ts) AS h, count(*) AS n FROM tsx GROUP BY hour(ts) ORDER BY h",
        ),
    ],
)
def test_derived_equals_fresh(engine, backend, cached, query):
    if "tsx" in cached:
        secs = pa.array(range(0, 86400 * 3, 977), pa.int64()).cast(pa.timestamp("s"))
        engine.load_table("tsx", pa.table({"ts": secs}))
    r = run2(engine, cached, query)
    assert r.outcome == "derived"
    truth = fresh(backend, query)
    assert r.table.column_names == truth.column_names
    if "ORDER BY" in query.upper():
        assert r.table.equals(truth)
    else:
        assert sorted(r.table.to_pylist(), key=repr) == sorted(truth.to_pylist(), key=repr)


@pytest.mark.parametrize(
    "cached, query",
    [
        (TOP10, "SELECT id, fare FROM trips ORDER BY fare DESC, id LIMIT 20"),  # needs more rows
        (TOP10, "SELECT id, fare FROM trips ORDER BY fare, id LIMIT 3"),  # different order
        (BY_CITY, "SELECT city, count(*) AS n FROM trips WHERE day > 3 GROUP BY city"),  # WHERE
        (BY_CITY, "SELECT city, max(fare) AS m FROM trips GROUP BY city"),  # column not in C
        (BY_CITY, "SELECT city FROM trips GROUP BY city ORDER BY min(fare)"),  # order key absent
        (BY_CITY, "SELECT day, count(*) AS n FROM trips GROUP BY day"),  # different GROUP BY
    ],
)
def test_not_derivable_executes(engine, cached, query):
    assert run2(engine, cached, query).outcome == "executed"


def test_exact_hit_still_wins(engine):
    assert run2(engine, BY_CITY, BY_CITY).outcome == "cache_hit"


def test_snapshot_change_blocks_derivation(engine):
    s = engine.session("a1")
    engine.run(s, BY_CITY)
    engine.append("trips", make_trips(100, seed=9, start_id=N_TRIPS + 1))
    r = engine.run(s, "SELECT city, count(*) AS n FROM trips GROUP BY city")
    assert r.outcome == "executed"


def test_pool_isolation(engine):
    engine.run(engine.session("a1"), BY_CITY)
    pid = engine.create_pool("p")
    r = engine.run(
        engine.session("a2", pool_id=pid), "SELECT city, count(*) AS n FROM trips GROUP BY city"
    )
    assert r.outcome == "executed"


def test_disabled_when_cache_disabled(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s", cache_enabled=False)
    seed(e)
    assert (
        run2(e, BY_CITY, "SELECT city, count(*) AS n FROM trips GROUP BY city").outcome
        == "executed"
    )
    e.close()


def test_derive_can_be_switched_off(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "s", derive_enabled=False)
    seed(e)
    assert (
        run2(e, BY_CITY, "SELECT city, count(*) AS n FROM trips GROUP BY city").outcome
        == "executed"
    )
    e.close()


def test_derived_is_free_logged_and_reusable(engine, backend):
    s = engine.session("a1")
    src = engine.run(s, BY_CITY)
    before = backend.executions
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city"
    r = engine.run(s, q)
    assert r.outcome == "derived" and backend.executions == before  # no base-table execution
    assert r.scorecard["served_from"] == "derived" and r.scorecard["rows_scanned"] == 0
    row = engine.read_log()[-1]
    assert row["outcome"] == "derived" and row["served_from"] == src.provenance.query_id
    assert row["result_ref"] and json.loads(row["scorecard"])["served_from"] == "derived"
    assert engine.run(s, q).outcome == "cache_hit"  # derived result is cached under its own key
    assert engine.stats()["derived"] == 1
