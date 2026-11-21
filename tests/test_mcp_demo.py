"""mcp_demo loop against a scripted fake Claude client: real stdio server, no network, no LLM."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pyarrow as pa
import pytest

from ukaidb.agents.mcp_demo import render_markdown, run_demo
from ukaidb.backend.ducklake import DuckLakeBackend
from ukaidb.engine.api import AgentEngine
from ukaidb.server.mcp import TOOL_NAMES

pytestmark = pytest.mark.ducklake

COUNT = "SELECT count(*) AS n FROM taxi WHERE total_amount < 0"


def _use(i: int, tool: str, /, **args):
    return SimpleNamespace(type="tool_use", id=f"t{i}", name=tool, input=args)


def _last_json(messages) -> dict:
    return json.loads(messages[-1]["content"][0]["content"])


class FakeClaude:
    """Walks the scripted steps; pool ids are read back from the previous tool result."""

    def __init__(self) -> None:
        self.n = 0
        self.pools: list[str] = []
        self.qid: str | None = None
        self.messages = SimpleNamespace(create=self.create)

    def create(self, *, messages, **_kw):
        n, self.n = self.n, self.n + 1
        if n == 3:  # result of run_query
            self.qid = _last_json(messages).get("query_id")
        if n in (4, 8):  # results of create_pool
            self.pools.append(_last_json(messages)["pool_id"])
        p1 = self.pools[0] if self.pools else None
        steps = [
            lambda: _use(n, "get_schema"),
            lambda: _use(n, "explain_query", sql=COUNT),
            lambda: _use(n, "run_query", sql=COUNT),
            lambda: _use(n, "create_pool", name="cleanup"),
            lambda: _use(
                n, "pool_write", pool_id=p1, table="taxi", op="delete", where="total_amount < 0"
            ),
            lambda: _use(n, "compare", sql=COUNT, pools=["main", p1]),
            lambda: _use(n, "diff_pool", pool_id=p1, table="taxi"),
            lambda: _use(n, "create_pool", name="scratch"),
            lambda: _use(n, "discard_pool", pool_id=self.pools[-1] if len(self.pools) > 1 else ""),
            lambda: _use(n, "check_pool", pool_id=p1),
            lambda: _use(n, "rebase_pool", pool_id=p1),
            lambda: _use(n, "merge_pool", pool_id=p1),
            lambda: _use(n, "explain_result", query_id=self.qid),
        ]
        usage = SimpleNamespace(input_tokens=1000, output_tokens=50)
        if n < len(steps):
            return SimpleNamespace(content=[steps[n]()], usage=usage, stop_reason="tool_use")
        text = SimpleNamespace(type="text", text="done")
        return SimpleNamespace(content=[text], usage=usage, stop_reason="end_turn")


def test_demo_uses_all_tools(tmp_path):
    lake = tmp_path / "lake"
    e = AgentEngine(DuckLakeBackend(lake), state_dir=tmp_path / "s0")
    amounts = [float(i - 10) for i in range(100)]  # 10 negatives
    e.load_table("taxi", pa.table({"id": list(range(100)), "total_amount": amounts}))
    e.close()
    rep = asyncio.run(run_demo(lake, FakeClaude(), state_dir=tmp_path / "s1"))
    assert rep["stop"] == "done" and rep["final"] == "done"
    assert rep["tools_used"] == sorted(TOOL_NAMES) and rep["tools_missing"] == []
    assert rep["usd"] > 0
    assert "merge_pool" in render_markdown(rep, "cmd")


def test_demo_cli_refuses_without_credentials_and_accepts_a_profile(monkeypatch, tmp_path, capsys):
    from ukaidb.agents import mcp_demo

    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    cfg = tmp_path / "anthropic"
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(cfg))
    assert mcp_demo.main(["--lake", str(tmp_path / "nolake")]) == 1
    assert "ant auth login" in capsys.readouterr().err
    (cfg / "credentials").mkdir(parents=True)
    (cfg / "credentials" / "default.json").write_text("{}")
    called = {}

    def fake_run_demo(lake, client, **kw):
        called["lake"] = lake
        return {"tools_used": [], "tools_missing": [], "usd": 0.0}

    monkeypatch.setattr(mcp_demo, "run_demo", lambda *a, **k: _coro(fake_run_demo(*a, **k)))
    import anthropic

    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: object())
    try:
        mcp_demo.main(["--lake", str(tmp_path / "nolake"), "--out", str(tmp_path / "t.md")])
    except Exception:
        pass  # only the credential gate is under test
    assert called  # the profile was accepted and the demo started


async def _coro(v):
    return v
