"""Phase 9 acceptance tests: the metrics (semantic) layer and condition M.

Contract: docs/history/phase9_plan.md and docs/DECISIONS.md "Phase 9 contracts".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.test_harness import TASKS, engine_factory, stub_check
from ukaidb.agents.base import AgentRun
from ukaidb.agents.tools import TOOLS, UNTRUSTED_PREFIX, ToolBox
from ukaidb.bench import harness
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.metrics import MetricDefs, metric_query

SPEC = {
    "trips": {
        "metrics": {
            "trips": {"sql": "count(*)", "description": "number of trips"},
            "revenue": {"sql": "sum(fare)", "description": "total fare"},
            "avg_fare": {"sql": "avg(fare)", "description": "mean fare"},
        },
        "dimensions": {
            "city": {"sql": "city", "description": "city"},
            "week": {"sql": "day // 7", "description": "week number"},
        },
    }
}
COLUMNS = {"trips": ["id", "city", "fare", "miles", "day"]}


@pytest.fixture
def defs():
    return MetricDefs(SPEC, columns=COLUMNS)


def bad(fn):
    with pytest.raises(UkaiError) as ei:
        fn()
    assert ei.value.code == "bad_metric_request" and ei.value.hint
    return ei.value


# ---------- canonical compile ----------


def test_same_grain_different_metrics_compile_identically(defs):
    a = defs.compile("trips", ["revenue"], by=["city"])
    b = defs.compile("trips", ["trips", "avg_fare"], by=["city"])
    assert a.sql == b.sql
    for m in ("trips", "revenue", "avg_fare"):  # always every metric of the table
        assert m in a.sql
    assert "ORDER BY" not in a.sql.upper() and "LIMIT" not in a.sql.upper()


def test_by_and_filter_order_do_not_matter(defs):
    f1 = [
        {"field": "fare", "op": ">", "value": 10},
        {"field": "city", "op": "in", "value": ["b", "a"]},
    ]
    f2 = [
        {"field": "city", "op": "in", "value": ["a", "b", "a"]},
        {"field": "fare", "op": ">", "value": 10},
    ]
    a = defs.compile("trips", ["trips"], by=["week", "city"], filters=f1)
    b = defs.compile("trips", ["revenue"], by=["city", "week"], filters=f2)
    assert a.sql == b.sql


def test_different_grain_or_filter_compiles_differently(defs):
    base = defs.compile("trips", ["trips"], by=["city"]).sql
    assert defs.compile("trips", ["trips"], by=["week"]).sql != base
    assert defs.compile("trips", ["trips"]).sql != base
    f = [{"field": "fare", "op": ">", "value": 10}]
    assert defs.compile("trips", ["trips"], by=["city"], filters=f).sql != base


def test_validation(defs):
    bad(lambda: defs.compile("nope", ["trips"]))
    bad(lambda: defs.compile("trips", ["profit"]))
    bad(lambda: defs.compile("trips", []))
    bad(lambda: defs.compile("trips", ["trips"], by=["zone"]))
    bad(lambda: defs.compile("trips", ["trips"], filters=[{"field": "x", "op": "=", "value": 1}]))
    bad(
        lambda: defs.compile(
            "trips", ["trips"], filters=[{"field": "fare", "op": "like", "value": 1}]
        )
    )
    bad(
        lambda: defs.compile(
            "trips", ["trips"], filters=[{"field": "fare", "op": "=", "value": None}]
        )
    )
    bad(
        lambda: defs.compile(
            "trips", ["trips"], filters=[{"field": "fare", "op": "between", "value": [1]}]
        )
    )
    bad(
        lambda: defs.compile(
            "trips", ["trips"], filters=[{"field": "fare", "op": "=", "value": {}}]
        )
    )


def test_values_are_literals_not_sql(defs, engine):
    evil = "x' OR 1=1; DROP TABLE trips; --"
    c = defs.compile("trips", ["trips"], filters=[{"field": "city", "op": "=", "value": evil}])
    assert "'x'' OR 1=1; DROP TABLE trips; --'" in c.sql
    r = metric_query(
        engine,
        engine.session("a"),
        defs,
        "trips",
        ["trips"],
        filters=[{"field": "city", "op": "=", "value": evil}],
    )
    assert r.table.column("trips").to_pylist() == [0]


# ---------- correctness against hand-written SQL ----------


def test_results_match_hand_written_sql(defs, engine):
    s = engine.session("a")
    r = metric_query(
        engine,
        s,
        defs,
        "trips",
        ["revenue", "trips"],
        by=["city"],
        filters=[{"field": "fare", "op": ">=", "value": 5}],
        order_by="revenue",
        limit=3,
    )
    want = engine.run(
        engine.session("b"),
        "SELECT city, sum(fare) AS revenue, count(*) AS trips FROM trips WHERE fare >= 5 "
        "GROUP BY city ORDER BY revenue DESC, city LIMIT 3",
    ).table
    assert r.table.column_names == ["city", "revenue", "trips"]
    assert r.table.column("city").to_pylist() == want.column("city").to_pylist()
    assert r.table.column("trips").to_pylist() == want.column("trips").to_pylist()
    got = r.table.column("revenue").to_pylist()
    assert got == pytest.approx(want.column("revenue").to_pylist(), rel=1e-12)


def test_dimension_expression_and_ascending_order(defs, engine):
    r = metric_query(
        engine,
        engine.session("a"),
        defs,
        "trips",
        ["trips"],
        by=["week"],
        order_by="week",
        desc=False,
    )
    want = engine.run(
        engine.session("b"),
        "SELECT day // 7 AS week, count(*) AS trips FROM trips GROUP BY 1 ORDER BY 1",
    )
    assert r.table.to_pylist() == want.table.to_pylist()


# ---------- reuse ----------


def test_same_grain_is_a_cache_hit_across_metrics(defs, engine):
    r1 = metric_query(engine, engine.session("a"), defs, "trips", ["revenue"], by=["city"])
    r2 = metric_query(engine, engine.session("b"), defs, "trips", ["avg_fare"], by=["city"])
    assert r1.result.outcome == "executed"
    assert r2.result.outcome == "cache_hit"
    assert r2.result.extra["served_from"] == r1.result.provenance.query_id
    r3 = metric_query(
        engine,
        engine.session("c"),
        defs,
        "trips",
        ["revenue"],
        by=["city"],
        filters=[{"field": "day", "op": "<", "value": 30}],
    )
    assert r3.result.outcome == "executed"


# ---------- ToolBox ----------


def test_toolbox_metric_tool_only_when_enabled(defs, engine):
    s = engine.session("a")
    plain = ToolBox(engine, s)
    assert [t["name"] for t in plain.tool_defs()] == [t["name"] for t in TOOLS]
    tb = ToolBox(engine, s, row_cap=2, metrics=defs)
    names = [t["name"] for t in tb.tool_defs()]
    assert names == [t["name"] for t in TOOLS] + ["metric"]
    desc = tb.tool_defs()[-1]["description"]
    for word in ("revenue", "avg_fare", "city", "week"):
        assert word in desc


def test_toolbox_metric_call_envelope_cap_and_errors(defs, engine):
    tb = ToolBox(engine, engine.session("a"), row_cap=2, metrics=defs)
    text, is_error = tb.execute_tool(
        "metric", {"table": "trips", "metrics": ["trips"], "by": ["city"]}
    )
    assert not is_error and text.startswith(UNTRUSTED_PREFIX)
    d = json.loads(text[len(UNTRUSTED_PREFIX) :])
    assert d["columns"] == ["city", "trips"] and len(d["rows"]) == 2
    assert d["row_count"] > 2 and d["truncated"] is True
    assert d["outcome"] == "executed" and d["query_id"] and "GROUP BY" in d["sql"]
    assert tb.queries == 1
    text, is_error = tb.execute_tool("metric", {"table": "trips", "metrics": ["profit"]})
    assert is_error and "bad_metric_request" in text and "Traceback" not in text
    assert tb.metric_query_ids == [d["query_id"]]


# ---------- condition M in the harness ----------


def test_condition_m_spec():
    from ukaidb.agents.claude_agent import METRIC_PROMPT_LINE

    m = harness.CONDITIONS["M"]
    assert m.cache and m.derive and m.metrics and not m.scorecard
    assert m.system_extra == METRIC_PROMPT_LINE
    assert not any(harness.CONDITIONS[c].metrics for c in ("A", "B", "S", "D"))


class MetricAgent:
    """Stand-in agent: in M it asks one metric at a shared grain (so attempts and tasks reuse),
    otherwise one SQL query."""

    simulated = True

    def __init__(self):
        self.system_extra = None

    def solve(self, question, toolbox, task_id=None, task=None):
        if any(t["name"] == "metric" for t in toolbox.tool_defs()):
            toolbox.execute_tool("metric", {"table": "trips", "metrics": ["trips"], "by": ["city"]})
        else:
            toolbox.run_query(f"SELECT count(*) AS n FROM trips WHERE id < {len(question)}")
        return AgentRun(1, True, 1, 0, 0, "submitted", 1)


def test_scripted_m_run_reports_adoption_and_cross_task_reuse(tmp_path):
    d = harness.run_benchmark(
        TASKS,
        agent_kind="scripted",
        model=None,
        conditions=["D", "M"],
        seeds=1,
        workers=2,
        out_dir=tmp_path,
        engine_factory=engine_factory,
        agent_factory=lambda seed: MetricAgent,
        row_cap=10_000,
        run_id="rm",
        metric_defs=MetricDefs(SPEC, columns=COLUMNS),
    )
    assert json.loads((Path(d) / "M" / "seed0" / "metric_queries.json").read_text())
    rep = harness.build_report(d, TASKS, check=stub_check)
    m, dd = rep["conditions"]["M"]["mean"], rep["conditions"]["D"]["mean"]
    assert m["metric_adoption_pct"] == 100.0 and m["metric_query_pct"] == 100.0
    assert dd["metric_adoption_pct"] == 0.0
    if len(TASKS) > 1:
        assert m["cross_task_reuse_pct"] > 0
    text = harness.format_report(rep)
    assert "cross-task reuse %" in text and "metric adoption %" in text


# ---------- real definitions ----------


@pytest.mark.real_data
def test_every_real_definition_compiles_and_runs(tmp_path):
    db = Path("data/real.duckdb")
    if not db.exists():
        pytest.skip("data/real.duckdb not built")
    import shutil

    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.engine.api import AgentEngine

    copy = tmp_path / "real.duckdb"
    shutil.copy(db, copy)
    e = AgentEngine(DuckDBBackend(str(copy)), state_dir=tmp_path / "s")
    try:
        defs = MetricDefs.load(Path("src/ukaidb/bench/metrics.json"), engine=e)
        for table in defs.tables():
            mets = defs.metric_names(table)
            for dim in [None, *defs.dimension_names(table)]:
                r = metric_query(
                    e, e.session("chk"), defs, table, mets, by=[dim] if dim else None, limit=3
                )
                assert r.table.num_rows >= 1, (table, dim)
    finally:
        e.close()
