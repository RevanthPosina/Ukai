"""Harness, ScriptedAgent and report on a tiny synthetic engine. Offline, no API key."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

from ukaidb.agents.base import AgentRun
from ukaidb.agents.claude_agent import SpendMeter
from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench import harness
from ukaidb.bench.__main__ import main
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine

TASKS = [
    {
        "id": "F1",
        "split": "dev",
        "dataset": "taxi",
        "question": "How many trips?",
        "reference_sql": "SELECT count(*) FROM trips",
        "answer": {"kind": "scalar"},
    },
    {
        "id": "F2",
        "split": "dev",
        "dataset": "taxi",
        "question": "Trips per city?",
        "reference_sql": "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city",
        "answer": {"kind": "rows", "ordered": True},
    },
    {
        "id": "F3",
        "split": "heldout",
        "dataset": "taxi",
        "question": "Average fare?",
        "reference_sql": "SELECT avg(fare) FROM trips",
        "answer": {"kind": "scalar"},
    },
]


@dataclass
class Verdict:
    correct: bool
    reason: str = ""


def stub_check(task, submitted):
    return Verdict(submitted is not None, "stub")


def engine_factory(state_dir: Path, cache_enabled: bool) -> AgentEngine:
    e = AgentEngine(DuckDBBackend(), state_dir=state_dir, cache_enabled=cache_enabled)
    e.load_table("trips", make_trips(2000, seed=3))
    return e


def run_bench(tmp_path, conds=("A", "B"), **kw):
    return harness.run_benchmark(
        TASKS,
        agent_kind="scripted",
        model=None,
        conditions=list(conds),
        seeds=2,
        workers=2,
        out_dir=tmp_path,
        engine_factory=engine_factory,
        agent_factory=lambda seed: lambda: ScriptedAgent(seed),
        row_cap=10_000,
        run_id="r1",
        **kw,
    )


def test_conditions_a_and_b(tmp_path):
    run_dir = run_bench(tmp_path)
    for k in range(2):
        a = [json.loads(x) for x in (run_dir / "A" / f"seed{k}" / "query_log.jsonl").open()]
        b = [json.loads(x) for x in (run_dir / "B" / f"seed{k}" / "query_log.jsonl").open()]
        assert {r["outcome"] for r in a} == {"executed"}  # no cache hits, no dedup in A
        assert sum(r["outcome"] in ("cache_hit", "deduped") for r in b) > 0
        assert {r["task_id"] for r in b} == {"F1", "F2", "F3"}
        assert {r["agent_id"] for r in b} == {f"B-s{k}-{t}" for t in ("F1", "F2", "F3")}
    rep = harness.build_report(run_dir, TASKS, stub_check)
    assert rep["label"] == "SIMULATED" and rep["agent"] == "scripted"
    A, B = rep["conditions"]["A"], rep["conditions"]["B"]
    assert A["seeds"] == B["seeds"] == 2
    assert A["mean"]["tasks_attempted"] == 3 and A["mean"]["tasks_solved"] == 3
    assert A["mean"]["cache_hit_rate"] == 0 and B["mean"]["cache_hit_rate"] > 0
    assert B["mean"]["scan_rows_total"] < A["mean"]["scan_rows_total"]
    # duplicate % depends only on the queries issued, so it is identical for A and B
    for sa, sb in zip(A["per_seed"], B["per_seed"], strict=True):
        assert sa["duplicate_query_pct"] == sb["duplicate_query_pct"] > 0
        assert sa["shape_duplicate_pct"] == sb["shape_duplicate_pct"]
        assert sa["queries_per_task"] == sb["queries_per_task"]
    assert A["mean"]["est_error_median"] is not None
    assert "llm_cost_usd" not in A["mean"]  # scripted: no LLM metrics
    assert json.loads((run_dir / "report.json").read_text())["label"] == "SIMULATED"
    text = harness.format_report(rep)
    assert "SIMULATED" in text and "| duplicate query % |" in text


def test_scripted_agent_is_deterministic_and_labelled(tmp_path):
    def solve(seed, tag):
        e = engine_factory(tmp_path / f"s{seed}{tag}", True)
        from ukaidb.agents.tools import ToolBox

        tb = ToolBox(e, e.session("a"), row_cap=10_000)
        run = ScriptedAgent(seed).solve("q", tb, "F2", task=TASKS[1])
        sqls = [r["sql"] for r in e.read_log()]
        e.close()
        return run, sqls

    r1, s1 = solve(5, "a")
    r2, s2 = solve(5, "b")
    assert s1 == s2 and r1.answer == r2.answer
    assert r1.simulated and r1.submitted and r1.stop == "submitted"
    assert s1[0].startswith("SELECT * FROM") and s1[1].startswith("SELECT count(*)")
    assert isinstance(r1.answer, list) and len(r1.answer) == 5  # one row per city


def test_report_dup_pct_counts_log_rows(tmp_path):
    d = tmp_path / "A" / "seed0"
    d.mkdir(parents=True)
    rows = [
        {"fp_exact": "a", "fp_shape": "s", "outcome": "executed", "actual_scan_rows": 10},
        {"fp_exact": "a", "fp_shape": "s", "outcome": "cache_hit"},
        {"fp_exact": "b", "fp_shape": "s", "outcome": "executed", "actual_scan_rows": 5},
        {"fp_exact": None, "fp_shape": None, "outcome": "error"},
    ]
    (d / "query_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    m = harness.seed_metrics(d, {}, stub_check, None)
    assert m["duplicate_query_pct"] == pytest.approx(100 / 3)
    assert m["shape_duplicate_pct"] == pytest.approx(200 / 3)
    assert m["scan_rows_total"] == 15 and m["cache_hit_rate"] == pytest.approx(1 / 3)


class SpendingAgent:
    """Stand-in for a paid agent: charges the meter, makes no queries."""

    def __init__(self, meter):
        self.meter = meter

    def solve(self, question, toolbox, task_id=None):
        self.meter.add(5_000_000, 0)  # $0.50 at haiku input price
        return AgentRun("x", True, 1, 5_000_000, 0, "submitted", 0)


def test_spend_meter_skips_unstarted_tasks(tmp_path):
    meter = SpendMeter("claude-haiku-5-5", cap_usd=0.50)
    run_dir = harness.run_benchmark(
        TASKS,
        agent_kind="claude",
        model="claude-haiku-5-5",
        conditions=["A"],
        seeds=1,
        workers=1,
        out_dir=tmp_path,
        engine_factory=engine_factory,
        agent_factory=lambda seed: lambda: SpendingAgent(meter),
        meter=meter,
        run_id="r2",
    )
    recs = [json.loads(x) for x in (run_dir / "A" / "seed0" / "records.jsonl").open()]
    assert sum(r["skipped"] for r in recs) == 2 and sum(not r["skipped"] for r in recs) == 1
    assert meter.spent == pytest.approx(0.50)
    rep = harness.build_report(run_dir, TASKS, stub_check)
    assert rep["label"] == "REAL (claude-haiku-5-5)"
    assert rep["conditions"]["A"]["mean"]["tasks_attempted"] == 1


def test_cli_claude_refuses_without_key(monkeypatch, capsys, tmp_path):
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(TASKS))
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    cfg = tmp_path / "anthropic"
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(cfg))
    assert main(["run", "--agent", "claude", "--condition", "A", "--tasks", str(tf)]) == 3
    assert "ant auth login" in capsys.readouterr().err
    (cfg / "credentials").mkdir(parents=True)
    (cfg / "credentials" / "default.json").write_text("{}")  # an `ant auth login` profile
    assert main(["run", "--agent", "claude", "--model", "gpt-9", "--tasks", str(tf)]) == 2
    (cfg / "credentials" / "default.json").unlink()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert main(["run", "--agent", "claude", "--model", "gpt-9", "--tasks", str(tf)]) == 2


def test_cli_estimate_and_scripted_run(tmp_path, capsys):
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(TASKS))
    assert main(["estimate", "--seeds", "3", "--conditions", "A,B", "--tasks", str(tf)]) == 0
    out = capsys.readouterr().out
    assert "no API calls" in out and "3 tasks x 3 seeds x 2 conditions" in out
    db = tmp_path / "t.duckdb"
    be = DuckDBBackend(str(db))
    be.load_table("trips", make_trips(500, seed=1))
    be.close()
    args = ["--db", str(db), "--out", str(tmp_path / "runs"), "--tasks", str(tf)]
    rc = main(["run", "--agent", "scripted", "--condition", "A,B", "--seeds", "1", *args])
    assert rc == 0
    (run_dir,) = (tmp_path / "runs").iterdir()
    assert main(["report", "--run", str(run_dir), "--tasks", str(tf)]) == 0
    assert "SIMULATED" in capsys.readouterr().out
    assert (run_dir / "report.json").exists()


def test_attempts_run_concurrently_and_are_recorded(tmp_path):
    run_dir = run_bench(tmp_path, conds=("B",), attempts=3)
    assert json.loads((run_dir / "meta.json").read_text())["attempts"] == 3
    for k in range(2):
        recs = [json.loads(x) for x in (run_dir / "B" / f"seed{k}" / "records.jsonl").open()]
        assert len(recs) == 9
        assert {(r["task_id"], r["attempt"]) for r in recs} == {
            (t["id"], i) for t in TASKS for i in range(3)
        }
        assert len({r["agent_id"] for r in recs}) == 9
        assert all(r["agent_id"] == f"B-s{k}-{r['task_id']}-a{r['attempt']}" for r in recs)
        log = [json.loads(x) for x in (run_dir / "B" / f"seed{k}" / "query_log.jsonl").open()]
        assert {r["agent_id"] for r in log} == {r["agent_id"] for r in recs}
    rep = harness.build_report(run_dir, TASKS, stub_check)
    assert rep["attempts"] == 3
    m = rep["conditions"]["B"]["mean"]
    assert m["tasks_attempted"] == 3 and m["tasks_solved"] == 3
    assert m["attempt_success_pct"] == 100
    assert "attempt success %" in harness.format_report(rep)
    assert "scan rows / attempt" in harness.format_report(rep)


def test_attempts_one_is_unchanged(tmp_path):
    run_dir = run_bench(tmp_path, conds=("A",))
    assert json.loads((run_dir / "meta.json").read_text())["attempts"] == 1
    recs = [json.loads(x) for x in (run_dir / "A" / "seed0" / "records.jsonl").open()]
    assert {r["agent_id"] for r in recs} == {f"A-s0-{t['id']}" for t in TASKS}
    assert {r["attempt"] for r in recs} == {0}
    rep = harness.build_report(run_dir, TASKS, stub_check)
    assert "attempt_success_pct" not in rep["conditions"]["A"]["mean"]
    assert "attempt success" not in harness.format_report(rep)


def test_attempt_success_counts_partial_success(tmp_path):
    d = tmp_path / "A" / "seed0"
    d.mkdir(parents=True)
    base = dict(
        task_id="F1", seed=0, condition="A", answer=1, submitted=True, stop="submitted",
        turns=1, input_tokens=0, output_tokens=0, queries=1, error=None, wall_s=0.1,
        skipped=False,
    )  # fmt: skip
    recs = [
        {**base, "agent_id": f"A-s0-F1-a{i}", "attempt": i, "answer": 1 if i == 2 else None}
        for i in range(4)
    ]
    recs = [{**r, "submitted": r["answer"] is not None} for r in recs]
    (d / "records.jsonl").write_text("\n".join(json.dumps(r) for r in recs))
    m = harness.seed_metrics(d, {"F1": TASKS[0]}, stub_check, None)
    assert m["tasks_attempted"] == 1 and m["tasks_solved"] == 1
    assert m["attempt_success_pct"] == pytest.approx(25.0)
    assert m["solve_rate"] == 1.0


def test_cli_estimate_multiplies_attempts(tmp_path, capsys):
    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(TASKS))
    args = ["estimate", "--seeds", "3", "--conditions", "A,B", "--tasks", str(tf)]
    assert main([*args, "--attempts", "3"]) == 0
    assert "3 tasks x 3 seeds x 2 conditions (A,B) x 3 attempts = 54." in capsys.readouterr().out
    one = harness.estimate_cost("claude-haiku-5-5", 3, 3, 2)
    three = harness.estimate_cost("claude-haiku-5-5", 3, 3, 2, attempts=3)
    assert three["agent_runs"] == 3 * one["agent_runs"] == 54
