"""Semantic layer over MCP and the commerce demo.
Contracts: docs/DECISIONS.md "Semantic layer over MCP and the commerce demo"."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

import pytest
from mcp import Client, StdioServerParameters

from ukaidb import _name
from ukaidb.agents.tools import UNTRUSTED_PREFIX
from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench import commerce
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.guards import Catalog
from ukaidb.engine.semantic import SemanticModel
from ukaidb.server.mcp import SEMANTIC_TOOL_NAMES, TOOL_NAMES, UkaiTools, build_server

MODEL = commerce.CATALOG_PATH.parent / "commerce_semantic.json"
LEAN = commerce.CATALOG_PATH.parent / "commerce_catalog_lean.json"
REQ = {
    "metrics": ["net_sales"],
    "group_by": ["customer_segment"],
    "filters": [{"dimension": "business_year", "op": "=", "value": 2024}],
}


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    d = tmp_path_factory.mktemp("mcpsem")
    path = d / "c.duckdb"
    commerce.prepare(str(path), base=None, seed=1, n_orders=500, truth_path=d / "t.json")
    return path


@pytest.fixture
def engine(db, tmp_path):
    e = AgentEngine(DuckDBBackend(str(db)), state_dir=tmp_path / "state")
    yield e
    e.close()


def _body(r):
    assert r["status"] == "ok", r
    assert r["result"].startswith(UNTRUSTED_PREFIX)
    return json.loads(r["result"][len(UNTRUSTED_PREFIX) :])


def test_tool_name_sets():
    assert len(TOOL_NAMES) == 12
    assert SEMANTIC_TOOL_NAMES == ("query_metrics", "explain_answer")
    assert not set(TOOL_NAMES) & set(SEMANTIC_TOOL_NAMES)


def test_query_metrics_and_explain_answer(engine):
    t = UkaiTools(engine, "alice", semantic=SemanticModel.load(MODEL))
    try:
        r = t.query_metrics(**REQ)
        body = _body(r)
        qid = r["query_id"]
        assert body["receipt"]["query_id"] == qid and body["sql"] and body["rows"]
        ex = t.explain_answer(qid)
        assert ex["status"] == "ok" and "Verified" in ex["explanation"]
        bad = t.query_metrics(metrics=["shipping_revenue"], group_by=["product_category"])
        assert bad["status"] == "error" and bad["error"]["code"] == "bad_semantic_request"
    finally:
        t.close()
    other = UkaiTools(engine, "bob", semantic=SemanticModel.load(MODEL))
    try:
        refused = other.explain_answer(qid)
        unknown = other.explain_answer("0" * 32)
        assert refused["status"] == "error" and unknown["status"] == "error"
        assert refused["error"]["code"] == unknown["error"]["code"]
    finally:
        other.close()


def test_without_a_model_the_tools_refuse(engine):
    t = UkaiTools(engine, "alice")
    try:
        r = t.query_metrics(**REQ)
        assert r["status"] == "error" and "--semantic" in (r["error"]["hint"] or "")
        assert t.explain_answer("0" * 32)["status"] == "error"
    finally:
        t.close()


def test_catalog_turns_on_guards_and_schema_shows_both(engine):
    t = UkaiTools(engine, "alice", semantic=SemanticModel.load(MODEL), catalog=Catalog.load(LEAN))
    try:
        body = _body(t.run_query("SELECT sum(amount) FROM order_lines"))
        assert any(c["check"] == "deprecated_column" for c in body["checks"])
        sch = t.get_schema()
        text = json.dumps(sch)
        assert "semantic_model" in text and "catalog" in text
    finally:
        t.close()
        engine.guards = None


def test_build_server_with_and_without_model(engine):
    assert build_server(engine) is not None
    assert build_server(engine, semantic=SemanticModel.load(MODEL)) is not None


def test_stdio_roundtrip_with_db_and_model(db, tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            f"{_name.PACKAGE}.server.cli",
            "mcp",
            "--db",
            str(db),
            "--state",
            str(tmp_path / "st"),
            "--semantic",
            str(MODEL),
            "--catalog",
            str(LEAN),
        ],
    )

    async def go():
        async with Client(params) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert names == set(TOOL_NAMES) | set(SEMANTIC_TOOL_NAMES)
            r = await c.call_tool("query_metrics", REQ)
            sc = r.structured_content
            assert sc["status"] == "ok" and sc["query_id"]
            ex = await c.call_tool("explain_answer", {"query_id": sc["query_id"]})
            assert "Verified" in ex.structured_content["explanation"]

    asyncio.run(go())


def test_mcp_cli_needs_exactly_one_source(tmp_path, db):
    base = [sys.executable, "-m", f"{_name.PACKAGE}.server.cli", "mcp"]
    none = subprocess.run(base, capture_output=True, text=True, timeout=60)
    assert none.returncode != 0
    both = subprocess.run(
        [*base, "--db", str(db), "--lake", str(tmp_path / "lake")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert both.returncode != 0


def _demo(*args):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            f"{_name.PACKAGE}.server.cli",
            "demo-commerce",
            "--pace",
            "0",
            *args,
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )


def test_demo_commerce_synthetic():
    p = _demo()
    assert p.returncode == 0, p.stderr
    out = p.stdout
    assert "SIMULATED data" in out
    for n in range(1, 6):
        assert f"Act {n}" in out, n
    assert "bad_semantic_request" in out and "at least one line" in out and "Verified" in out


def test_demo_commerce_on_a_db_does_not_write_it(db):
    before = db.stat().st_mtime_ns, db.stat().st_size
    p = _demo("--db", str(db))
    assert p.returncode == 0, p.stderr
    assert "SIMULATED data" not in p.stdout
    assert (db.stat().st_mtime_ns, db.stat().st_size) == before
    assert _demo("--db", str(db.parent / "missing.duckdb")).returncode == 1
