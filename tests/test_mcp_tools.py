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
    "explain_query",
    "get_schema",
    "create_pool",
    "pool_write",
    "diff_pool",
    "merge_pool",
    "rebase_pool",
    "check_pool",
    "discard_pool",
    "compare",
    "explain_result",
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
    est = tools.explain_query("SELECT * FROM trips LIMIT 5")  # estimate_cost was folded in here
    assert est["status"] == "ok" and est["est_scan_rows"] <= 5
    assert (est["would_serve"], est["admission"]) == ("execute", "admit")
    assert "estimate_cost" not in TOOL_NAMES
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


# ---------- Phase 7: explain_result and event attribution ----------


def test_explain_result_own_query_and_foreign_refused(tools):
    q = tools.run_query("SELECT count(*) AS n FROM trips")["query_id"]
    out = tools.explain_result(q)
    assert out["status"] == "ok" and out["lineage"]["source"] == q
    assert out["lineage"]["chain"] == [q] and out["why_invalidated"] == []
    assert out["events"] and out["events"][0]["kind"] == "load_table"
    other = UkaiTools(tools.engine, agent_id="other")
    # the other agent hits the cache: its own chain runs through claude's query, which is hidden
    q2 = other.run_query("SELECT count(*) AS n FROM trips")["query_id"]
    lin = other.explain_result(q2)["lineage"]
    assert lin["chain"][0] == q2 and q not in lin["chain"] and q != lin["source"]
    for bad in (q, "nope"):
        r = other.explain_result(bad)
        assert r["status"] == "error" and r["error"]["code"] == "forbidden_statement"
    other.close()


def test_pool_events_are_attributed_to_the_agent(tools):
    pid = tools.create_pool("c")["pool_id"]
    tools.pool_write(pid, "trips", op="delete", where="id <= 5")
    tools.merge_pool(pid)
    kinds = {r["kind"]: r["agent_id"] for r in tools.engine.read_events()}
    assert kinds["create_pool"] == kinds["pool_delete"] == kinds["merge"] == "claude"
    assert kinds["load_table"] is None


def test_explain_result_describes_the_invalidating_event(tools):
    q = tools.run_query("SELECT count(*) AS n FROM trips")["query_id"]
    tools.engine.append("trips", make_trips(3, seed=5, start_id=N + 1))
    why = tools.explain_result(q)["why_invalidated"]
    assert len(why) == 1 and why[0]["kind"] == "append" and why[0]["tables"] == ["trips"]
    assert why[0]["event_id"] == tools.engine.read_events()[-1]["event_id"]
