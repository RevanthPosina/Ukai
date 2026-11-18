"""`ukai demo --offline` end to end on a tiny synthetic lake: each act's key event is printed
and the source lake is left untouched. Offline means act 1 uses SIMULATED scripted agents."""

from __future__ import annotations

import datetime as dt
import hashlib
import random

import pyarrow as pa
import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.engine.api import AgentEngine
from ukaidb.server.cli import main

pytestmark = pytest.mark.ducklake


def tiny_taxi(n: int = 3000) -> pa.Table:
    rng = random.Random(7)
    t0 = dt.datetime(2024, 1, 1)
    return pa.table(
        {
            "vendor_id": pa.array([rng.randint(1, 2) for _ in range(n)], pa.int32()),
            "pickup_at": pa.array(
                [t0 + dt.timedelta(seconds=rng.randint(0, 90 * 86400)) for _ in range(n)],
                pa.timestamp("us"),
            ),
            "passenger_count": pa.array([rng.randint(0, 4) for _ in range(n)], pa.int64()),
            "trip_distance": pa.array(
                [rng.choice([1.5, 3.2, 8.0, 150.0]) for _ in range(n)], pa.float64()
            ),
            "total_amount": pa.array(
                [rng.choice([9.5, 20.0, 45.0, 160.0]) for _ in range(n)], pa.float64()
            ),
            "payment_type": pa.array([rng.randint(1, 4) for _ in range(n)], pa.int64()),
        }
    )


def digest(root) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and "state" not in p.relative_to(root).parts:
            h.update(str(p.relative_to(root)).encode() + p.read_bytes())
    return h.hexdigest()


def test_demo_offline_all_acts(tmp_path, capsys):
    lake = tmp_path / "lake"
    e = AgentEngine(DuckLakeBackend(lake), state_dir=tmp_path / "s")
    e.load_table("taxi", tiny_taxi())
    e.close()
    before = digest(lake)

    rc = main(["demo", "--lake", str(lake), "--offline", "--pace", "0"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "SIMULATED" in out
    assert "cache_hit" in out or "derived" in out  # act 1
    assert "killed_wall_time" in out  # act 2
    assert "cross_join" in out  # act 3
    assert "merge_conflict" in out and "rebased" in out  # act 4
    assert "reuse" in out and "LLM tokens" in out  # act 5
    assert "Act 6: what did this merge affect?" in out  # act 6
    assert digest(lake) == before  # the lake the demo was pointed at is not written


def test_demo_missing_lake(tmp_path, capsys):
    assert main(["demo", "--lake", str(tmp_path / "nope"), "--offline"]) == 1
    assert "no lake" in capsys.readouterr().err
