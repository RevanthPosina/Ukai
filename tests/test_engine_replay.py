"""engine-replay: a logged SQL stream re-run through a fresh engine, derive on vs off."""

from __future__ import annotations

import json

import duckdb

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.__main__ import main
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine

BY_CITY = "SELECT city, count(*) AS n, sum(fare) AS f FROM trips GROUP BY city"
SUB = "SELECT city AS c, count(*) AS n FROM trips GROUP BY city ORDER BY c"
DUP_NAMES = "SELECT city, city FROM trips GROUP BY city"


def _make(tmp_path):
    db = tmp_path / "t.duckdb"
    eng = AgentEngine(DuckDBBackend(str(db)), state_dir=tmp_path / "s")
    eng.load_table("trips", make_trips(2000, seed=1))
    eng.close()
    seed = tmp_path / "run" / "A" / "seed0"
    seed.mkdir(parents=True)
    rows = [
        {"ts": float(i), "agent_id": "a1", "outcome": "executed", "sql": sql}
        for i, sql in enumerate([BY_CITY, SUB, DUP_NAMES, "SELECT nope FROM trips"])
    ]
    rows[-1]["outcome"] = "error"  # not a successful row: must be ignored
    (seed / "query_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    return db, tmp_path / "run"


def test_engine_replay_both_modes(tmp_path, capsys):
    db, run = _make(tmp_path)
    before = db.read_bytes()
    assert main(["engine-replay", "--run", str(run), "--db", str(db), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["off"]["outcomes"]["derived"] == 0 and out["off"]["outcomes"]["executed"] == 3
    assert out["on"]["outcomes"]["derived"] == 1 and out["on"]["outcomes"]["executed"] == 2
    assert out["on"]["derived_wrong"] == 0 and out["on"]["derived_ok"] == 1
    assert out["on"]["reuse_rate"] > out["off"]["reuse_rate"]
    assert db.read_bytes() == before  # the real database is never modified
    assert duckdb.connect(str(db), read_only=True).execute("select 1").fetchall()
