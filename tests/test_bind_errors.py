"""Phase 12A acceptance: binding errors an agent can fix in one turn.
Contracts: docs/DECISIONS.md "Phase 12 contracts"."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ukaidb.agents.tools import ToolBox
from ukaidb.bench import commerce
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    e = AgentEngine(state_dir=tmp_path_factory.mktemp("bind"))
    commerce.load(e, commerce.generate(seed=42, n_orders=300))
    yield e
    e.close()


def _err(engine, sql, agent="agent"):
    s = engine.session(agent)
    try:
        with pytest.raises(UkaiError) as ei:
            engine.run(s, sql)
    finally:
        engine.close_session(s)
    e = ei.value
    assert e.code == "sql_error" and e.details is not None
    assert "EXPLAIN (FORMAT JSON)" not in e.message
    assert set(e.details) >= {"kind", "name", "suggestions", "columns"}
    return e


def _log(engine):
    p = Path(engine.state_dir) / "query_log.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]


def test_unknown_column(engine):
    e = _err(engine, "SELECT sum(amount_usd) FROM order_lines")
    d = e.details
    assert d["kind"] == "unknown_column" and d["name"] == "amount_usd"
    assert "order_lines.net_amount" in d["suggestions"] and len(d["suggestions"]) <= 5
    assert "net_amount" in d["columns"]["order_lines"]
    assert "net_amount" in e.hint


def test_unknown_table(engine):
    e = _err(engine, "SELECT count(*) FROM order_line")
    assert e.details["kind"] == "unknown_table" and e.details["name"] == "order_line"
    assert e.details["suggestions"][0] == "order_lines"
    assert "order_lines" in e.hint


def test_ambiguous_column(engine):
    e = _err(
        engine, "SELECT order_key FROM orders o JOIN order_lines l ON o.order_key = l.order_key"
    )
    assert e.details["kind"] == "ambiguous_column" and e.details["name"] == "order_key"
    assert "o.order_key" in e.hint and "l.order_key" in e.hint
    assert set(e.details["columns"]) >= {"orders", "order_lines"}


def test_type_error(engine):
    e = _err(engine, "SELECT count(*) FROM orders WHERE order_ts = 5")
    assert e.details["kind"] == "type_error"


def test_syntax_error(engine):
    e = _err(engine, "SELEC 1")
    assert e.details["kind"] == "syntax"


def test_one_log_row_per_failure(engine):
    before = len(_log(engine))
    _err(engine, "SELECT nope FROM orders")
    rows = _log(engine)
    assert len(rows) == before + 1
    assert rows[-1]["outcome"] == "error" and rows[-1]["error_code"] == "sql_error"


def test_failed_binds_cost_no_quota(engine):
    engine.set_quota("tight", AgentQuota(capacity=2000, refill_per_s=0.0))
    for _ in range(10):
        _err(engine, "SELECT nope FROM orders", agent="tight")
    s = engine.session("tight")
    try:
        n = engine.run(s, "SELECT count(*) FROM orders").table.column(0)[0].as_py()
    finally:
        engine.close_session(s)
    assert n == 300


def test_toolbox_returns_details(engine):
    s = engine.session("agent")
    try:
        box = ToolBox(engine, s)
        text, is_err = box.execute_tool("run_query", {"sql": "SELECT amount_usd FROM orders"})
    finally:
        engine.close_session(s)
    body = json.loads(text.split("\n", 1)[1])
    assert is_err and body["error"]["details"]["kind"] == "unknown_column"
    assert body["error"]["hint"]


def test_hint_labels_deprecated_suggestions(engine):
    from ukaidb.engine.guards import Catalog

    e0 = _err(engine, "SELECT sum(amount_usd) FROM order_lines")
    assert "order_lines.amount" in e0.details["suggestions"]  # no catalog: just names
    engine.guards = Catalog.load(commerce.CATALOG_PATH)
    try:
        e = _err(engine, "SELECT sum(amount_usd) FROM order_lines")
    finally:
        engine.guards = None
    assert "order_lines.amount (deprecated; use order_lines.net_amount)" in e.hint


def test_stray_trailing_quote_gets_a_specific_hint(engine):
    e = _err(engine, "SELECT count(*) FROM orders WHERE status <> 'cancelled'\"")
    assert e.details["kind"] == "syntax"
    assert "stray double quote" in e.hint
