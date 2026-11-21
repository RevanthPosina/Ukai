"""Transport test: the MCP server over a real stdio subprocess (`ukai mcp`), driven by the
SDK client. No network and no LLM."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from mcp import Client, StdioServerParameters

from ukaidb import _name
from ukaidb.agents.tools import UNTRUSTED_PREFIX
from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine
from ukaidb.server.mcp import TOOL_NAMES

pytestmark = pytest.mark.ducklake

N = 500


def _payload(result) -> dict:
    sc = result.structured_content
    assert sc is not None and sc["status"] == "ok", sc
    text = sc["result"]
    assert text.startswith(UNTRUSTED_PREFIX)
    return json.loads(text[len(UNTRUSTED_PREFIX) :])


def test_stdio_roundtrip(tmp_path):
    lake = tmp_path / "lake"
    e = AgentEngine(DuckLakeBackend(lake), state_dir=tmp_path / "s0")
    e.load_table("trips", make_trips(N, seed=1, start_id=1))
    e.close()  # the server process owns the lake from here
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", f"{_name.PACKAGE}.server.cli", "mcp", "--lake", str(lake)],
    )

    async def go():
        async with Client(params) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == set(TOOL_NAMES) and len(names) == 13
            r = await c.call_tool("run_query", {"sql": "SELECT count(*) AS n FROM trips"})
            assert not r.is_error and _payload(r)["rows"] == [[N]]
            r = await c.call_tool("create_pool", {"name": "t"})
            assert r.structured_content["status"] == "ok" and r.structured_content["pool_id"]
            bad = await c.call_tool("run_query", {"sql": "DROP TABLE trips"})
            assert bad.structured_content["error"]["code"] == "forbidden_statement"

    asyncio.run(go())
