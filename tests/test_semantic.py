"""Phase 11 acceptance: semantic layer and auditable answers.
Contracts: docs/DECISIONS.md "Phase 11 contracts"; plan: docs/phase11_plan.md."""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import pytest

from ukaidb.agents.tools import ToolBox
from ukaidb.bench import commerce
from ukaidb.bench.harness import CONDITIONS, run_benchmark
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.provenance import Provenance
from ukaidb.engine.semantic import SemanticModel, compile, explain_answer, query

from .test_cli import ukai

MODEL_PATH = commerce.CATALOG_PATH.parent / "commerce_semantic.json"
CONTOSO = Path(__file__).resolve().parents[1] / "data" / "raw" / "contoso" / "parquet"


def _between(a, b):
    return {"dimension": "business_date", "op": "between", "value": [a, b]}


def _eq(d, v):
    return {"dimension": d, "op": "=", "value": v}


Y2024 = _eq("business_year", 2024)

# Every expressible commerce task as a metric request. Output = group_by dims, then metrics.
REQUESTS = {
    "C-T1-1": {"metrics": ["net_sales"], "filters": [Y2024]},
    "C-T1-2": {"metrics": ["shipping_revenue"], "filters": [_between("2024-01-01", "2024-06-30")]},
    "C-T1-3": {"metrics": ["gross_sales"], "group_by": ["product_category"], "filters": [Y2024]},
    "C-T2-1": {
        "metrics": ["net_revenue"],
        "group_by": ["business_month"],
        "filters": [_between("2025-01-01", "2025-06-30")],
    },
    "C-T2-2": {"metrics": ["net_revenue"], "group_by": ["product_category"], "filters": [Y2024]},
    "C-T2-3": {"metrics": ["net_revenue"], "filters": [_between("2024-07-01", "2024-09-30")]},
    "C-T3-1": {
        "metrics": ["shipping_revenue"],
        "filters": [Y2024, _eq("product_category", "Computers")],
    },
    "C-T3-2": {
        "metrics": ["shipping_revenue"],
        "filters": [Y2024, _eq("product_category", "Cell phones")],
    },
    "C-T3-3": {
        "metrics": ["shipping_revenue"],
        "group_by": ["store_country"],
        "filters": [Y2024, _eq("product_category", "Home Appliances")],
    },
    "C-T4-1": {"metrics": ["net_sales"], "filters": [_between("2024-07-01", "2024-12-31")]},
    "C-T4-2": {"metrics": ["avg_net_sales_per_line"], "filters": [Y2024]},
    "C-T4-3": {"metrics": ["net_sales"], "group_by": ["store_country"], "filters": [Y2024]},
    "C-T5-1": {"metrics": ["net_sales"], "group_by": ["customer_segment"], "filters": [Y2024]},
    "C-T5-2": {
        "metrics": ["net_sales"],
        "filters": [_eq("customer_segment", "Gold"), _between("2025-01-01", "2025-06-30")],
    },
    "C-T5-3": {
        "metrics": ["net_sales"],
        "group_by": ["customer_segment"],
        "filters": [_between("2024-10-01", "2024-12-31")],
    },
    "C-T6-1": {
        "metrics": ["net_sales"],
        "filters": [_eq("fiscal_year", 2025), _eq("fiscal_quarter", 2)],
    },
    "C-T6-2": {
        "metrics": ["net_sales"],
        "group_by": ["fiscal_quarter"],
        "filters": [_eq("fiscal_year", 2024)],
    },
    "C-T6-3": {
        "metrics": ["gross_sales"],
        "filters": [_eq("fiscal_year", 2025), _eq("fiscal_quarter", 1)],
    },
    "C-T7-1": {"metrics": ["net_sales"], "filters": [_eq("business_date", "2024-11-29")]},
    "C-T7-2": {
        "metrics": ["net_sales"],
        "group_by": ["business_date"],
        "filters": [_between("2024-12-02", "2024-12-08")],
    },
    "C-T7-3": {"metrics": ["net_sales"], "filters": [_eq("business_date", "2025-03-12")]},
    "C-T8-1": {"metrics": ["net_sales"], "filters": [Y2024]},
    "C-T8-2": {
        "metrics": ["net_sales"],
        "group_by": ["product_category"],
        "filters": [_between("2025-01-01", "2025-06-30")],
    },
    "C-T8-3": {"metrics": ["net_sales"], "filters": [_between("2024-10-01", "2024-12-31")]},
    "C-N-8": {"metrics": ["order_count"], "group_by": ["order_status"]},
}
OUT_OF_MODEL = {"C-N-1", "C-N-2", "C-N-3", "C-N-4", "C-N-5", "C-N-6", "C-N-7"}


@pytest.fixture(scope="module")
def model():
    return SemanticModel.load(MODEL_PATH)


@pytest.fixture(
    scope="module",
    params=["synthetic", pytest.param("contoso", marks=pytest.mark.real_data)],
)
def engine(request, tmp_path_factory):
    if request.param == "contoso":
        if not (CONTOSO / "orders.parquet").exists():
            pytest.skip("Contoso parquet not extracted to data/raw/contoso/parquet")
        tables = commerce.generate(seed=42, n_orders=None, base=CONTOSO)
    else:
        tables = commerce.generate(seed=42, n_orders=3000)
    e = AgentEngine(state_dir=tmp_path_factory.mktemp("semantic"))
    commerce.load(e, tables)
    yield e
    e.close()


@pytest.fixture(scope="module")
def tasks():
    return {t["id"]: t for t in json.loads(commerce.TASKS_PATH.read_text())}


def _norm(v):
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()[:10]
    return v


def _rows(table):
    cols = [c.to_pylist() for c in table.columns]
    return [tuple(_norm(c[i]) for c in cols) for i in range(table.num_rows)]


def _same(a, b):
    if len(a) != len(b):
        return False
    key = lambda r: tuple(str(x) for x in r if not isinstance(x, float))  # noqa: E731
    for ra, rb in zip(sorted(a, key=key), sorted(b, key=key), strict=True):
        if len(ra) != len(rb):
            return False
        for x, y in zip(ra, rb, strict=True):
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                if not math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-6):
                    return False
            elif x != y:
                return False
    return True


def _run(engine, sql):
    s = engine.session("ref")
    try:
        return engine.run(s, sql).table
    finally:
        engine.close_session(s)


def _log_rows(engine):
    p = Path(engine.state_dir) / "query_log.jsonl"
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ---------- model ----------


def test_model_loads_and_hashes(model):
    assert len(model.hash) == 16 and int(model.hash, 16) >= 0
    assert SemanticModel.load(MODEL_PATH).hash == model.hash
    spec = json.loads(MODEL_PATH.read_text())
    spec["metrics"]["net_sales"]["description"] += " "
    assert SemanticModel.from_dict(spec).hash != model.hash


def test_model_validation_rejects_bad_specs():
    spec = json.loads(MODEL_PATH.read_text())
    bad = json.loads(json.dumps(spec))
    bad["metrics"]["net_sales"]["base"] = "nowhere"
    with pytest.raises(ValueError):
        SemanticModel.from_dict(bad)
    bad = json.loads(json.dumps(spec))
    bad["metrics"]["net_sales"]["agg"] = "median"
    with pytest.raises(ValueError):
        SemanticModel.from_dict(bad)
    bad = json.loads(json.dumps(spec))
    bad["dimensions"]["store_country"]["type"] = "float"
    with pytest.raises(ValueError):
        SemanticModel.from_dict(bad)


def test_describe_lists_everything(model):
    text = model.describe()
    spec = json.loads(MODEL_PATH.read_text())
    for name, d in {**spec["metrics"], **spec["dimensions"]}.items():
        assert name in text and d["description"] in text, name
    assert "at least one" in text  # the line-filter rule is explained to the agent


def test_coverage_is_what_the_plan_says(tasks):
    assert set(REQUESTS) | OUT_OF_MODEL == set(tasks)
    assert not set(REQUESTS) & OUT_OF_MODEL


# ---------- correctness by construction ----------


@pytest.mark.parametrize("task_id", sorted(REQUESTS))
def test_layer_answer_equals_reference(engine, model, tasks, task_id):
    s = engine.session("agent")
    try:
        r = query(engine, s, model, REQUESTS[task_id], task_id=task_id)
    finally:
        engine.close_session(s)
    ref = _rows(_run(engine, tasks[task_id]["reference_sql"]))
    assert _same(_rows(r.table), ref), (task_id, r.sql)
    assert r.receipt["query_id"] == r.result.provenance.query_id


def test_compile_is_deterministic_and_pure(model):
    req = REQUESTS["C-T3-3"]
    a, b = compile(model, req), compile(model, json.loads(json.dumps(req)))
    assert a.sql == b.sql and a.grain == "order"
    shuffled = {**req, "filters": list(reversed(req["filters"]))}
    assert compile(model, shuffled).sql == a.sql  # filters are normalized


def test_output_columns_and_default_order(engine, model):
    s = engine.session("agent")
    try:
        r = query(engine, s, model, REQUESTS["C-T6-2"])
    finally:
        engine.close_session(s)
    assert r.table.column_names == ["fiscal_quarter", "net_sales"]
    qs = r.table.column("fiscal_quarter").to_pylist()
    assert qs == sorted(qs)


def test_line_filter_on_order_metric_is_explained(model):
    c = compile(model, REQUESTS["C-T3-1"])
    assert any("at least one line" in n and "product_category" in n for n in c.notes)
    assert "line_base" in c.sql


def test_limit_and_order_by(engine, model):
    req = {
        "metrics": ["net_sales"],
        "group_by": ["store_country"],
        "filters": [Y2024],
        "order_by": ["net_sales"],
        "limit": 2,
    }
    s = engine.session("agent")
    try:
        r = query(engine, s, model, req)
    finally:
        engine.close_session(s)
    vals = r.table.column("net_sales").to_pylist()
    assert len(vals) == 2 and vals == sorted(vals)


# ---------- bad requests never reach the engine ----------


@pytest.mark.parametrize(
    "req",
    [
        {"metrics": []},
        {"metrics": ["no_such_metric"]},
        {"metrics": ["net_sales"], "group_by": ["no_such_dim"]},
        {"metrics": ["net_sales", "shipping_revenue"]},  # mixed grain
        {"metrics": ["shipping_revenue"], "group_by": ["product_category"]},  # fan-out
        {
            "metrics": ["net_sales"],
            "filters": [{"dimension": "business_year", "op": "~", "value": 1}],
        },
        {"metrics": ["net_sales"], "filters": [_eq("business_year", "2024")]},  # int expected
        {"metrics": ["net_sales"], "filters": [_eq("business_year", True)]},
        {"metrics": ["net_sales"], "filters": [_eq("business_date", "29/11/2024")]},
        {
            "metrics": ["net_sales"],
            "filters": [{"dimension": "business_date", "op": "between", "value": ["2024-01-01"]}],
        },
        {
            "metrics": ["net_sales"],
            "filters": [{"dimension": "store_country", "op": "in", "value": []}],
        },
        {"metrics": ["net_sales"], "order_by": ["store_country"]},  # not in the output
        {"metrics": ["net_sales"], "limit": 0},
        {"metrics": ["net_sales"], "bogus": 1},
    ],
)
def test_bad_requests_are_refused_before_the_engine(engine, model, req):
    before = len(_log_rows(engine))
    s = engine.session("agent")
    try:
        with pytest.raises(UkaiError) as ei:
            query(engine, s, model, req)
    finally:
        engine.close_session(s)
    assert ei.value.code == "bad_semantic_request" and ei.value.hint
    assert len(_log_rows(engine)) == before


def test_string_values_cannot_inject_sql(engine, model):
    req = {"metrics": ["net_sales"], "filters": [_eq("store_country", "x' OR 1=1 --")]}
    s = engine.session("agent")
    try:
        r = query(engine, s, model, req)
    finally:
        engine.close_session(s)
    assert r.table.num_rows == 1 and r.table.column(0)[0].as_py() is None  # no store matches


# ---------- log, receipt, explanation ----------


def test_one_log_row_with_annotation_and_receipt(engine, model):
    before = len(_log_rows(engine))
    s = engine.session("agent")
    try:
        r = query(engine, s, model, REQUESTS["C-T3-1"], task_id="C-T3-1")
    finally:
        engine.close_session(s)
    rows = _log_rows(engine)
    assert len(rows) == before + 1
    row = rows[-1]
    ann = json.loads(row["annotation"])
    assert ann["kind"] == "semantic" and ann["model_hash"] == model.hash
    assert ann["request"]["metrics"] == ["shipping_revenue"]
    assert row["query_id"] == r.receipt["query_id"] and row["sql"] == r.sql
    rc = r.receipt
    for k in ("model_hash", "request", "metrics", "dimensions", "filters_text", "notes", "sql"):
        assert k in rc, k
    assert rc["metrics"][0]["name"] == "shipping_revenue"
    assert any("Computers" in f for f in rc["filters_text"])
    assert {d["name"] for d in rc["dimensions"]} >= {"business_year", "product_category"}
    assert rc["snapshot_ids"] == dict(r.result.provenance.snapshot_ids)


def test_plain_run_rows_have_no_annotation(engine):
    _run(engine, "SELECT 1 AS x")
    assert _log_rows(engine)[-1]["annotation"] is None


def test_explain_answer_verifies_against_model(engine, model):
    s = engine.session("agent")
    try:
        r = query(engine, s, model, REQUESTS["C-T5-1"])
    finally:
        engine.close_session(s)
    row = next(x for x in _log_rows(engine) if x["query_id"] == r.receipt["query_id"])
    text = explain_answer(model, row)
    spec = json.loads(MODEL_PATH.read_text())
    assert spec["metrics"]["net_sales"]["description"] in text
    assert spec["dimensions"]["customer_segment"]["description"] in text
    assert "Verified" in text and model.hash in text
    assert "2024" in text  # the filter, in words
    changed = json.loads(MODEL_PATH.read_text())
    changed["metrics"]["net_sales"]["filter"] = "true"
    text2 = explain_answer(SemanticModel.from_dict(changed), row)
    assert "Verified" not in text2 and "changed" in text2.lower()


def test_explain_answer_refuses_plain_rows(engine, model):
    _run(engine, "SELECT 2 AS y")
    with pytest.raises(UkaiError) as ei:
        explain_answer(model, _log_rows(engine)[-1])
    assert ei.value.code == "bad_semantic_request"


def test_explain_answer_accepts_provenance(engine, model):
    s = engine.session("agent")
    try:
        r = query(engine, s, model, REQUESTS["C-T1-1"])
    finally:
        engine.close_session(s)
    prov = Provenance.from_state_dir(engine.state_dir)
    row = prov.query_row(r.receipt["query_id"])
    text = explain_answer(model, row, provenance=prov)
    assert "stale" not in text.lower()  # nothing was written since


# ---------- agent tools ----------


def _tool(box, name, args):
    text, is_err = box.execute_tool(name, args)
    return json.loads(text.split("\n", 1)[1]), is_err


def test_toolbox_offers_tools_only_with_a_model(engine, model):
    s = engine.session("agent")
    try:
        plain = ToolBox(engine, s)
        names = {t["name"] for t in plain.tool_defs()}
        assert "query_metrics" not in names and "explain_answer" not in names
        box = ToolBox(engine, s, semantic=model)
        names = {t["name"] for t in box.tool_defs()}
        assert {"query_metrics", "explain_answer"} <= names
        assert box.schema()["semantic_model"] == model.describe()
    finally:
        engine.close_session(s)


def test_toolbox_query_metrics_and_explain(engine, model):
    s = engine.session("agent")
    try:
        box = ToolBox(engine, s, semantic=model, task_id="C-T5-1")
        out, err = _tool(box, "query_metrics", REQUESTS["C-T5-1"])
        assert not err and out["status"] == "ok" and "checks" not in out
        qid = out["query_id"]
        assert out["receipt"]["query_id"] == qid and out["sql"]
        assert box.queries == 1 and box.receipt()["query_ids"] == [qid]
        assert box.semantic_query_ids == [qid]
        exp, err = _tool(box, "explain_answer", {"query_id": qid})
        assert not err and "Verified" in json.dumps(exp)
        bad, err = _tool(box, "query_metrics", {"metrics": ["nope"]})
        assert err and bad["error"]["code"] == "bad_semantic_request"
        other = ToolBox(engine, s, semantic=model)
        refused, err = _tool(other, "explain_answer", {"query_id": qid})
        assert err  # another toolbox's id is refused like an unknown one
        unknown, err2 = _tool(other, "explain_answer", {"query_id": "0" * 32})
        assert err2 and refused["error"]["code"] == unknown["error"]["code"]
    finally:
        engine.close_session(s)


def test_toolbox_query_metrics_omits_checks_even_with_guards(engine, model):
    from ukaidb.engine.guards import Catalog

    engine.guards = Catalog.load(commerce.CATALOG_PATH)
    s = engine.session("agent")
    try:
        box = ToolBox(engine, s, semantic=model)
        out, _ = _tool(box, "query_metrics", REQUESTS["C-T3-1"])
        assert out["status"] == "ok" and "checks" not in out
    finally:
        engine.close_session(s)
        engine.guards = None


# ---------- harness and CLI ----------


def test_condition_l_spec():
    spec = CONDITIONS["L"]
    assert spec.semantic and spec.guards and spec.derive
    assert not CONDITIONS["D"].semantic and not CONDITIONS["G"].semantic


def test_run_benchmark_needs_a_model_for_l(tmp_path):
    with pytest.raises(ValueError, match="semantic"):
        run_benchmark(
            [],
            agent_kind="scripted",
            model=None,
            conditions=["L"],
            seeds=1,
            workers=1,
            out_dir=tmp_path,
            engine_factory=lambda *a, **k: None,
            agent_factory=lambda seed: lambda: None,
        )


def test_bench_cli_runs_l_with_a_model(tmp_path):
    from ukaidb.bench.__main__ import main

    db = tmp_path / "c.duckdb"
    commerce.prepare(str(db), base=None, seed=1, n_orders=300, truth_path=tmp_path / "t.json")
    tasks = [t for t in json.loads(commerce.TASKS_PATH.read_text()) if t["split"] == "dev"][:2]
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(tasks))
    args = ["run", "--agent", "scripted", "--condition", "D,L", "--seeds", "1", "--split", "dev"]
    args += ["--db", str(db), "--tasks", str(tf), "--out", str(tmp_path / "runs")]
    args += ["--catalog", str(commerce.CATALOG_PATH), "--semantic", str(MODEL_PATH)]
    assert main(args) == 0
    run_dir = next((tmp_path / "runs").iterdir())
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["semantic"] == {"D": False, "L": True}
    assert meta["semantic_hash"] == SemanticModel.load(MODEL_PATH).hash
    report = (run_dir / "report.md").read_text()
    assert "semantic adoption" in report


def test_cli_explain_answer(tmp_path):
    db = tmp_path / "c.duckdb"
    commerce.prepare(str(db), base=None, seed=1, n_orders=300, truth_path=tmp_path / "t.json")
    state = tmp_path / "state"
    from ukaidb.backend.duckdb import DuckDBBackend

    e = AgentEngine(DuckDBBackend(str(db)), state_dir=state)
    m = SemanticModel.load(MODEL_PATH)
    s = e.session("agent")
    r = query(e, s, m, REQUESTS["C-T1-1"])
    e.run(s, "SELECT 1 AS x")
    plain_qid = _log_rows(e)[-1]["query_id"]
    e.close_session(s)
    e.close()
    common = ["--state", str(state), "--model", str(MODEL_PATH)]
    ok = ukai("explain-answer", r.receipt["query_id"], *common, cwd=tmp_path)
    assert ok.returncode == 0 and "Verified" in ok.stdout, ok.stderr
    assert ukai("explain-answer", "f" * 32, *common, cwd=tmp_path).returncode == 1
    assert ukai("explain-answer", plain_qid, *common, cwd=tmp_path).returncode == 1
