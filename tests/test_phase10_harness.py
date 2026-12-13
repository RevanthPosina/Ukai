"""Phase 10 acceptance: condition G, catalog plumbing, receipts and report rows.
Offline: scripted (SIMULATED) agent on the synthetic commerce base."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.bench import checker, commerce, harness
from ukaidb.bench.datasets import json_safe
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.guards import Catalog


@pytest.fixture(scope="module")
def tables():
    return commerce.generate(seed=1, n_orders=500)


@pytest.fixture(scope="module")
def catalog():
    return Catalog.load(commerce.CATALOG_PATH)


@pytest.fixture(scope="module")
def dev_tasks():
    tasks = json.loads(commerce.TASKS_PATH.read_text())
    return harness.select_tasks(tasks, "dev")


def make_factory(tables):
    def factory(state_dir: Path, cache_enabled: bool) -> AgentEngine:
        e = AgentEngine(state_dir=state_dir, cache_enabled=cache_enabled)
        commerce.load(e, tables)
        return e

    return factory


@pytest.fixture(scope="module")
def truths(tables, dev_tasks, tmp_path_factory):
    e = make_factory(tables)(tmp_path_factory.mktemp("truth"), True)
    out = {}
    for t in dev_tasks:
        s = e.session("truth")
        tb = e.run(s, t["reference_sql"]).table
        e.close_session(s)
        rows = [[json_safe(v) for v in r.values()] for r in tb.to_pylist()]
        out[t["id"]] = rows[0][0] if t["answer"]["kind"] == "scalar" else rows
    e.close()
    return out


def test_condition_g_spec():
    g, d = harness.CONDITIONS["G"], harness.CONDITIONS["D"]
    assert g.guards and g.cache and g.derive and not g.scorecard and not g.metrics
    assert g.system_extra is None  # no prompt change: same knowledge, plus enforcement
    assert not d.guards
    assert all(not harness.CONDITIONS[c].guards for c in ("A", "B", "S", "D", "M"))


def test_guards_condition_requires_catalog(tmp_path, tables, dev_tasks):
    with pytest.raises(ValueError, match="catalog"):
        harness.run_benchmark(
            dev_tasks,
            agent_kind="scripted",
            model=None,
            conditions=["G"],
            seeds=1,
            workers=1,
            out_dir=tmp_path,
            engine_factory=make_factory(tables),
            agent_factory=lambda seed: lambda: ScriptedAgent(seed),
        )


class Probe(ScriptedAgent):
    """Scripted agent that records the catalog text its toolbox shows."""

    seen: dict[str, set] = {}

    def solve(self, q, toolbox, task_id=None, *, task=None):
        cond = "G" if toolbox.engine.guards is not None else "D"
        Probe.seen.setdefault(cond, set()).add(toolbox.schema().get("catalog"))
        return super().solve(q, toolbox, task_id, task=task)


def test_scripted_d_and_g_run(tmp_path, tables, catalog, dev_tasks, truths):
    Probe.seen = {}
    run_dir = harness.run_benchmark(
        dev_tasks,
        agent_kind="scripted",
        model=None,
        conditions=["D", "G"],
        seeds=1,
        workers=2,
        out_dir=tmp_path,
        engine_factory=make_factory(tables),
        agent_factory=lambda seed: lambda: Probe(seed),
        row_cap=10_000,
        run_id="p10",
        catalog=catalog,
    )
    # identical knowledge in both conditions
    assert Probe.seen["D"] == Probe.seen["G"] == {catalog.describe()}
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["guards"] == {"D": False, "G": True}
    assert meta["catalog_hash"] == catalog.hash

    for cond in ("D", "G"):
        recs = [json.loads(x) for x in (run_dir / cond / "seed0" / "records.jsonl").open()]
        assert len(recs) == len(dev_tasks)
        for r in recs:
            assert r["receipt"]["catalog_hash"] == catalog.hash
            assert r["receipt"]["query_ids"]
        log = [json.loads(x) for x in (run_dir / cond / "seed0" / "query_log.jsonl").open()]
        if cond == "D":
            assert all(row.get("checks") is None for row in log)
        else:
            assert all(isinstance(json.loads(row["checks"]), list) for row in log)

    def check(task, sub):
        return checker.check(task, sub, truth=truths[task["id"]])

    rep = harness.build_report(run_dir, dev_tasks, check)
    g = rep["conditions"]["G"]["per_seed"][0]
    d = rep["conditions"]["D"]["per_seed"][0]
    for m in (g, d):
        assert m["trap_accuracy_pct"] == 100.0 and m["control_accuracy_pct"] == 100.0
        assert set(m["trap_accuracy_by_trap"]) == {f"T{i}" for i in range(1, 9)}
    # reference SQL never warns; the scripted agent's random exploration may legitimately
    # touch a deprecated column, so the attempt-level false-alarm rate is not asserted here
    refs = {t["reference_sql"] for t in dev_tasks}
    g_log = [json.loads(x) for x in (run_dir / "G" / "seed0" / "query_log.jsonl").open()]
    ref_rows = [row for row in g_log if row["sql"] in refs]
    assert ref_rows and all(json.loads(row["checks"]) == [] for row in ref_rows)
    assert g["guard_false_alarm_pct"] is not None and g["guard_flagged_wrong_pct"] is None
    assert g["guard_ms_median"] is not None
    assert d["guard_false_alarm_pct"] is None and d["guard_ms_median"] is None


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows))


def test_report_trap_and_guard_rows(tmp_path):
    tasks = {
        "A1": {"id": "A1", "trap": "T1", "answer": {"kind": "scalar"}},
        "A2": {"id": "A2", "trap": "T3", "answer": {"kind": "scalar"}},
        "C1": {"id": "C1", "trap": "none", "answer": {"kind": "scalar"}},
    }
    base = dict(
        seed=0,
        condition="G",
        submitted=True,
        stop="submitted",
        turns=1,
        input_tokens=0,
        output_tokens=0,
        queries=1,
        error=None,
        wall_s=0.1,
        skipped=False,
    )
    recs = [
        {**base, "task_id": "A1", "agent_id": "G-A1-a0", "answer": 1, "attempt": 0},  # right
        {**base, "task_id": "A1", "agent_id": "G-A1-a1", "answer": 0, "attempt": 1},  # wrong
        {**base, "task_id": "A2", "agent_id": "G-A2-a0", "answer": 0, "attempt": 0},  # wrong
        {**base, "task_id": "C1", "agent_id": "G-C1-a0", "answer": 1, "attempt": 0},  # right
    ]
    warn = json.dumps([{"check": "fanout"}])
    log = [
        {"agent_id": "G-A1-a0", "outcome": "executed", "checks": "[]", "guard_ms": 1.0},
        {"agent_id": "G-A1-a1", "outcome": "executed", "checks": warn, "guard_ms": 2.0},
        {"agent_id": "G-A2-a0", "outcome": "executed", "checks": "[]", "guard_ms": 3.0},
        {"agent_id": "G-C1-a0", "outcome": "executed", "checks": warn, "guard_ms": 4.0},
    ]
    d = tmp_path / "G" / "seed0"
    d.mkdir(parents=True)
    _write_jsonl(d / "records.jsonl", recs)
    _write_jsonl(d / "query_log.jsonl", log)

    class V:
        def __init__(self, ok):
            self.correct, self.reason = ok, ""

    m = harness.seed_metrics(d, tasks, lambda t, a: V(a == 1), None)
    assert m["trap_accuracy_pct"] == pytest.approx(100 / 3)  # 1 of 3 trap attempts
    assert m["control_accuracy_pct"] == 100.0
    assert m["trap_accuracy_by_trap"] == {"T1": 50.0, "T3": 0.0}
    assert m["guard_false_alarm_pct"] == 50.0  # C1 right but warned; A1-a0 right, clean
    assert m["guard_flagged_wrong_pct"] == 50.0  # A1-a1 wrong and warned; A2 wrong, clean
    assert m["guard_ms_median"] == 2.5


def test_report_rows_none_without_traps(tmp_path):
    d = tmp_path / "A" / "seed0"
    d.mkdir(parents=True)
    _write_jsonl(d / "query_log.jsonl", [{"outcome": "executed"}])
    m = harness.seed_metrics(d, {}, lambda t, a: None, None)
    for k in (
        "trap_accuracy_pct",
        "control_accuracy_pct",
        "trap_accuracy_by_trap",
        "guard_false_alarm_pct",
        "guard_flagged_wrong_pct",
        "guard_ms_median",
    ):
        assert m[k] is None, k


def test_cli_run_passes_catalog(tmp_path, capsys):
    from ukaidb.bench.__main__ import main

    db = tmp_path / "c.duckdb"
    commerce.prepare(str(db), base=None, seed=1, n_orders=300, truth_path=tmp_path / "t.json")
    tasks = [t for t in json.loads(commerce.TASKS_PATH.read_text()) if t["split"] == "dev"][:2]
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(tasks))
    args = ["run", "--agent", "scripted", "--condition", "D,G", "--seeds", "1", "--split", "dev"]
    args += ["--db", str(db), "--tasks", str(tf), "--out", str(tmp_path / "runs")]
    args += ["--catalog", str(commerce.CATALOG_PATH)]
    assert main(args) == 0
    run_dir = next((tmp_path / "runs").iterdir())
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["guards"] == {"D": False, "G": True}
    assert meta["catalog_hash"] == Catalog.load(commerce.CATALOG_PATH).hash
    assert meta["catalog_path"] == str(commerce.CATALOG_PATH)
