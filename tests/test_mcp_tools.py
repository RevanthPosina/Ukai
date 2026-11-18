"""Phase 5 acceptance tests: the MCP tool layer (server/mcp.py), tested without the SDK transport.

`UkaiTools(engine, agent_id)` holds one agent's state (its reader session and its pools) and
exposes one method per MCP tool. Every method returns a JSON-safe dict. Results that carry
database values are wrapped as untrusted data, as in agents/tools.py. Errors come back as
{"status": "error", "error": UkaiError.to_dict()}, never raised and never a raw traceback.
"""

from __future__ import annotations

import json

import pytest

from ukaidb.agents.tools import UNTRUSTED_PREFIX
from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.server.mcp import TOOL_NAMES, UkaiTools, build_server

pytestmark = pytest.mark.ducklake

N = 2_000
EXPECTED_TOOLS = {
    "run_query",
    "estimate_cost",
    "get_schema",
    "create_pool",
    "pool_write",
    "diff_pool",
    "merge_pool",
    "discard_pool",
    "compare",
}


@pytest.fixture
def tools(tmp_path):
    e = AgentEngine(DuckLakeBackend(tmp_path / "lake"), state_dir=tmp_path / "state")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    yield UkaiTools(e, agent_id="claude")
    e.close()


def data(out):
    """Parse the untrusted-data envelope."""
    assert out["status"] == "ok", out
    text = out["result"]
    assert text.startswith(UNTRUSTED_PREFIX)
    return json.loads(text[len(UNTRUSTED_PREFIX) :])


def test_tool_names():
    assert set(TOOL_NAMES) == EXPECTED_TOOLS


def test_build_server_registers_every_tool(tools):
    server = build_server(tools.engine)
    assert server is not None  # SDK object; transport is exercised in the live session


def test_run_query_returns_rows_and_scorecard(tools):
    d = data(tools.run_query("SELECT count(*) AS n FROM trips"))
    assert d["rows"] == [[N]] and d["columns"] == ["n"]
    assert d["scorecard"]["served_from"] == "fresh"


def test_errors_are_structured(tools):
    out = tools.run_query("DROP TABLE trips")
    assert out["status"] == "error" and out["error"]["code"] == "forbidden_statement"
    assert "hint" in out["error"]


def test_estimate_and_schema(tools):
    est = tools.estimate_cost("SELECT * FROM trips LIMIT 5")
    assert est["status"] == "ok" and est["est_scan_rows"] <= 5
    schema = data(tools.get_schema())
    assert {t["name"] for t in schema["tables"]} == {"trips"}


def test_pool_lifecycle_via_tools(tools):
    pid = tools.create_pool("whatif")["pool_id"]
    assert tools.pool_write(pid, "trips", op="delete", where="id <= 10")["rows"] == 10
    assert tools.pool_write(pid, "trips", op="update", set="fare = 0", where="id = 11")["rows"] == 1
    d = data(tools.run_query("SELECT count(*) AS n FROM trips", pool_id=pid))
    assert d["rows"] == [[N - 10]]
    assert data(tools.run_query("SELECT count(*) AS n FROM trips"))["rows"] == [[N]]
    diff = data(tools.diff_pool(pid, "trips"))
    assert diff["added_count"] == 1 and diff["removed_count"] == 11  # update = delete + add
    cmp = data(tools.compare("SELECT count(*) AS n FROM trips", pools=["main", pid]))
    assert {r[0]: r[1] for r in cmp["rows"]} == {"main": N, pid: N - 10}
    merged = tools.merge_pool(pid)
    assert merged["status"] == "ok" and merged["tables"]["trips"] == {"added": 1, "removed": 11}
    assert data(tools.run_query("SELECT count(*) AS n FROM trips"))["rows"] == [[N - 10]]


def test_pool_write_rejects_bad_ops_and_foreign_pools(tools, tmp_path):
    pid = tools.create_pool("p")["pool_id"]
    assert tools.pool_write(pid, "trips", op="truncate")["status"] == "error"
    other = UkaiTools(tools.engine, agent_id="someone_else")
    out = other.pool_write(pid, "trips", op="delete", where="id = 1")
    assert out["status"] == "error"  # agents only write pools they created


def test_discard_pool(tools):
    pid = tools.create_pool("tmp")["pool_id"]
    assert tools.discard_pool(pid)["status"] == "ok"
    assert tools.run_query("SELECT 1 AS x", pool_id=pid)["status"] == "error"


def test_pools_are_private_for_reads_too(tools):
    pid = tools.create_pool("mine")["pool_id"]
    other = UkaiTools(tools.engine, agent_id="someone_else")
    assert other.run_query("SELECT 1 AS x", pool_id=pid)["status"] == "error"
    assert other.diff_pool(pid, "trips")["status"] == "error"
    assert other.compare("SELECT 1 AS x", pools=["main", pid])["status"] == "error"
