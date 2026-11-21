"""CLI and MCP surface of Phase 8: explain, stats (and explain_query id hiding)."""

from __future__ import annotations

import json

import pytest

from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.server.mcp import UkaiTools

from .test_cli import ukai


def _init(tmp_path):
    db, state = str(tmp_path / "u.duckdb"), str(tmp_path / "st")
    common = ["--db", db, "--state", state]
    assert ukai("init", "--synthetic", "500", *common, cwd=tmp_path).returncode == 0
    return common


def test_cli_explain_json_and_no_log_row(tmp_path):
    common = _init(tmp_path)
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city"
    out = json.loads(ukai("explain", q, "--json", *common, cwd=tmp_path).stdout)
    assert out["safety"] == "ok" and out["would_serve"] == "execute"
    assert out["admission"] == "admit" and out["est_scan_rows"] == 500
    log = ukai("log", "--json", *common, cwd=tmp_path)
    assert log.stdout.strip() == ""  # explain wrote no log row
    ukai("run", q, *common, cwd=tmp_path)
    out = json.loads(ukai("explain", q, *common, cwd=tmp_path).stdout)
    assert out["would_serve"] == "cache_hit" and out["source_query_id"]


def test_cli_stats(tmp_path):
    common = _init(tmp_path)
    ukai("run", "SELECT count(*) AS n FROM trips WHERE fare > 1", *common, cwd=tmp_path)
    ukai("run", "SELECT count(*) AS n FROM trips WHERE fare > 2", *common, cwd=tmp_path)
    ukai("run", "SELECT 1 AS x", *common, cwd=tmp_path)
    rows = json.loads(ukai("stats", "--json", *common, cwd=tmp_path).stdout)
    assert rows[0]["calls"] == 2 and "fare >" in rows[0]["example_sql"]
    top1 = json.loads(ukai("stats", "--json", "--top", "1", *common, cwd=tmp_path).stdout)
    assert len(top1) == 1
    by_agent = json.loads(ukai("stats", "--by", "agent", "--json", *common, cwd=tmp_path).stdout)
    assert [r["key"] for r in by_agent] == ["cli"] and by_agent[0]["calls"] == 3
    text = ukai("stats", *common, cwd=tmp_path)
    assert text.returncode == 0 and "calls" in text.stdout and "example_sql" in text.stdout


@pytest.mark.ducklake
def test_mcp_explain_query_hides_other_agents_ids(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(300, seed=1, start_id=1))
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city"
    mine, other = UkaiTools(e, agent_id="me"), UkaiTools(e, agent_id="other")
    assert mine.explain_query(q)["would_serve"] == "execute"
    mine.run_query(q)
    own = mine.explain_query(q)
    assert own["would_serve"] == "cache_hit" and len(own["source_query_id"]) == 32
    foreign = other.explain_query(q)
    assert foreign["would_serve"] == "cache_hit"
    assert foreign["source_query_id"] == "another agent's result"
    bad = other.explain_query("DROP TABLE trips")
    assert bad["status"] == "ok" and bad["safety"] == "forbidden_statement"
    pid = mine.create_pool("p")["pool_id"]
    r = other.explain_query(q, pool_id=pid)
    assert r["status"] == "error" and r["error"]["code"] == "forbidden_statement"
    mine.close()
    other.close()
    e.close()
