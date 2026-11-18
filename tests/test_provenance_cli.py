"""Builder's extra tests for Phase 7: failed merges and gc in the event log, CLI commands."""

from __future__ import annotations

import json

import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.server.cli import main

from .conftest import FakeClock

Q = "SELECT city, count(*) AS n FROM trips GROUP BY city"


@pytest.fixture
def lake(tmp_path):
    clk = FakeClock()
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state", clock=clk)
    e.clk = clk
    e.load_table("trips", make_trips(500, seed=1, start_id=1))
    yield e
    e.close()


@pytest.mark.ducklake
def test_failed_merge_writes_no_event_and_gc_is_one_event(lake):
    a = lake.create_pool("a")
    b = lake.create_pool("b", ttl_s=10)
    c = lake.create_pool("c", ttl_s=10)
    for p in (a, b):
        lake.pool_delete(lake.session("w", role="writer", pool_id=p), "trips", "id <= 5")
    lake.merge_pool(a)
    n = len(lake.read_events())
    with pytest.raises(UkaiError) as ei:
        lake.merge_pool(b)
    assert ei.value.code == "merge_conflict"
    assert len(lake.read_events()) == n  # nothing written for the failed merge
    lake.clk.advance(11)
    assert sorted(lake.gc()) == sorted([b, c])
    ev = lake.read_events()[n:]
    assert [r["kind"] for r in ev] == ["gc", "gc"] and len({r["event_id"] for r in ev}) == 1
    assert lake.gc() == [] and len(lake.read_events()) == n + 2  # an empty gc writes nothing


def test_cli_provenance_commands(engine, tmp_path, capsys):
    q = engine.run(engine.session("a"), Q).provenance.query_id
    engine.append("trips", make_trips(3, seed=9, start_id=900_001))
    ev = engine.read_events()[-1]["event_id"]
    state = str(engine.state_dir)

    def run(*argv):
        capsys.readouterr()
        rc = main([*argv, "--state", state])
        return rc, capsys.readouterr().out

    rc, out = run("why", q, "--json")
    assert rc == 0 and json.loads(out)["events"] == [ev]
    rc, out = run("lineage", q, "--json")
    assert rc == 0 and json.loads(out)["source"] == q
    rc, out = run("impact", ev)
    assert rc == 0 and q in out and "stale:" in out
    rc, out = run("events", "--tail", "1", "--json")
    assert rc == 0 and json.loads(out)["event_id"] == ev
    rc, out = run("graph", "export", str(tmp_path / "g"))
    assert rc == 0 and (tmp_path / "g" / "edges.parquet").exists()
    rc, _ = run("lineage", "nope")
    assert rc == 2
