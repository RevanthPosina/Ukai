"""Tombstone `op` column: written by delete/update, and migrated on older lakes."""

from __future__ import annotations

import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine

pytestmark = pytest.mark.ducklake


def _ops(e):
    be = e.backend
    with be._admin:
        schemas = be._con.execute(
            "SELECT schema_name FROM duckdb_schemas() WHERE schema_name LIKE 'pool%'"
        ).fetchall()
        sch = schemas[0][0]
        rows = be._con.execute(f'SELECT op FROM lake."{sch}"."__tomb_trips"').fetchall()
        return sorted(str(r[0]) for r in rows)


def test_ops_recorded_and_old_tombstone_tables_migrate(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(100, seed=1, start_id=1))
    pid = e.create_pool("p")
    w = e.session("w", role="writer", pool_id=pid)
    e.pool_delete(w, "trips", "id <= 2")
    e.pool_update(w, "trips", "fare = 0", "id = 5")
    assert _ops(e) == ["delete", "delete", "update"]
    # simulate a lake written before the op column existed
    be = e.backend
    with be._admin:
        sch = be._con.execute(
            "SELECT schema_name FROM duckdb_schemas() WHERE schema_name LIKE 'pool%'"
        ).fetchall()[0][0]
        be._con.execute(f'ALTER TABLE lake."{sch}"."__tomb_trips" DROP COLUMN op')
    assert e.check_pool(pid)["mergeable"] is True  # missing column reads as delete
    e.pool_update(w, "trips", "fare = 1", "id = 6")  # migrates, then records 'update'
    assert _ops(e).count("update") == 1
    assert e.merge_pool(pid)["tables"]["trips"] == {"added": 2, "removed": 4}
    e.close()
