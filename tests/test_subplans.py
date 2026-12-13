"""Sub-plan hashing and redundancy metrics. Offline; a tiny DuckDB file stands in for the DB."""

from __future__ import annotations

import copy
import json

import duckdb
import pytest

from ukaidb.bench.__main__ import main
from ukaidb.bench.legacy import subplans


def node(name, children=(), card="10", **info):
    return {
        "name": name,
        "children": list(children),
        "extra_info": {**info, "Estimated Cardinality": card},
    }


def scan(card="10", flt="(a > 5)"):
    return node("SEQ_SCAN", card=card, Table="t", Filters=flt)


def test_identical_plans_identical_hashes():
    p = node("PROJECTION", [node("FILTER", [scan()], Expression="x")], Projections="a")
    assert subplans.plan_hashes(p) == subplans.plan_hashes(copy.deepcopy(p))
    hs = subplans.plan_hashes([p])  # a list of roots is accepted too
    assert hs == subplans.plan_hashes(p)
    assert [n for _, n in hs] == [1, 2, 3]  # bottom-up, subtree sizes
    assert len({h for h, _ in hs}) == 3


def test_shared_scan_shares_only_leaf_hash():
    a = node("PROJECTION", [scan()], Projections="a")
    b = node("ORDER_BY", [node("PROJECTION", [scan()], Projections="b")], Order="a")
    ha, hb = subplans.plan_hashes(a), subplans.plan_hashes(b)
    shared = {h for h, _ in ha} & {h for h, _ in hb}
    assert shared == {ha[0][0]} and ha[0][1] == 1
    assert subplans.plan_hashes(node("SEQ_SCAN", Table="t", Filters="(a > 6)"))[0][0] != ha[0][0]


def test_estimated_cardinality_ignored_but_other_info_not():
    a = node("PROJECTION", [scan(card="10")], card="10", Projections="a")
    b = node("PROJECTION", [scan(card="9999")], card="1", Projections="a")
    assert subplans.plan_hashes(a) == subplans.plan_hashes(b)
    c = node("PROJECTION", [scan(card="10")], Projections="other")
    assert subplans.plan_hashes(a)[0] == subplans.plan_hashes(c)[0]
    assert subplans.plan_hashes(a)[1] != subplans.plan_hashes(c)[1]


def test_child_order_matters():
    x, y = scan(flt="(a > 1)"), scan(flt="(a > 2)")
    j1, j2 = node("JOIN", [x, y]), node("JOIN", [y, x])
    assert subplans.plan_hashes(j1)[-1] != subplans.plan_hashes(j2)[-1]


def _row(sql, task, agent, fp="x"):
    return {"sql": sql, "task_id": task, "agent_id": agent, "fp_exact": fp, "outcome": "executed"}


def make_run(tmp_path):
    db = tmp_path / "d.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE t AS SELECT range AS a, range % 3 AS b FROM range(100)")
    con.execute("CREATE TABLE u AS SELECT range AS a FROM range(10)")
    con.close()
    run = tmp_path / "run"
    seed0 = [
        _row("SELECT * FROM t WHERE a>5", "T1", "A-s0-T1-a0"),
        _row("SELECT * FROM t WHERE a>5 ORDER BY a", "T1", "A-s0-T1-a1"),
        _row("SELECT * FROM t WHERE a>5", "T2", "A-s0-T2-a0"),
        _row("SELECT * FROM u", "T2", "A-s0-T2-a0"),
        _row("SELEC nonsense", "T2", "A-s0-T2-a1"),  # parses to a fingerprint, cannot EXPLAIN
        _row("SELEC", "T2", "A-s0-T2-a1", fp=None),  # parse failure: skipped entirely
    ]
    seed1 = [_row("SELECT * FROM u", "T1", "A-s1-T1-a0")]
    for k, rows in enumerate([seed0, seed1]):
        d = run / "A" / f"seed{k}"
        d.mkdir(parents=True)
        (d / "query_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
    (run / "meta.json").write_text(json.dumps({"conditions": ["A"], "agent": "scripted"}))
    return run, db


def test_metrics_hand_checked(tmp_path):
    run, db = make_run(tmp_path)
    con = duckdb.connect(str(db), read_only=True)
    m = subplans.seed_subplan_metrics(run / "A" / "seed0" / "query_log.jsonl", con)
    # plans: q1 = [L], q2 = [L, s2, s3, s4], q3 = [L], q4 = [U]  -> 7 sub-plans, 5 distinct
    assert m["subplans_total"] == 7 and m["subplans_distinct"] == 5
    assert m["duplicate_pct"] == pytest.approx(100 * 2 / 7)
    assert m["leaf_duplicate_pct"] == pytest.approx(50.0)  # 4 leaves, 2 distinct
    assert m["inner_duplicate_pct"] == pytest.approx(0.0)  # 3 inner, 3 distinct
    # (task, hash) pairs: T1: L,s2,s3,s4; T2: L,U -> 6; only (T1, L) is in 2 agents
    assert m["cross_attempt_shared_pct"] == pytest.approx(100 / 6)
    # distinct hashes: L,s2,s3,s4,U; only L is under 2 tasks
    assert m["cross_task_shared_pct"] == pytest.approx(20.0)
    assert m["queries_analyzed"] == 4 and m["queries_unexplainable"] == 1
    con.close()

    res = subplans.analyze_run(run, db)
    c = res["conditions"]["A"]
    assert c["seeds"] == 2
    # seed1: one query, one leaf: no duplicates, no cross-attempt/task sharing
    assert c["per_seed"][1]["duplicate_pct"] == 0
    assert c["mean"]["duplicate_pct"] == pytest.approx((100 * 2 / 7 + 0) / 2)
    assert c["mean"]["queries_analyzed"] == pytest.approx(2.5)
    text = subplans.format_table(res)
    assert "| sub-plan duplicate % | 14.3 |" in text and "| metric | A |" in text


def test_empty_log_gives_none_not_crash(tmp_path):
    con = duckdb.connect()
    m = subplans.seed_subplan_metrics(tmp_path / "missing.jsonl", con)
    assert m["subplans_total"] == 0 and m["duplicate_pct"] is None
    assert m["cross_task_shared_pct"] is None


def test_cli_subplans_on_scripted_run(tmp_path, capsys):
    from tests.test_harness import TASKS
    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.bench.synthetic import make_trips

    tf = tmp_path / "tasks.json"
    tf.write_text(json.dumps(TASKS))
    db = tmp_path / "t.duckdb"
    be = DuckDBBackend(str(db))
    be.load_table("trips", make_trips(500, seed=1))
    be.close()
    out = tmp_path / "runs"
    rc = main(
        ["run", "--agent", "scripted", "--condition", "A,B", "--seeds", "1", "--attempts", "3"]
        + ["--db", str(db), "--out", str(out), "--tasks", str(tf)]
    )
    assert rc == 0
    capsys.readouterr()
    (run_dir,) = out.iterdir()
    assert json.loads((run_dir / "meta.json").read_text())["attempts"] == 3
    assert main(["subplans", "--run", str(run_dir), "--db", str(db), "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert set(res["conditions"]) == {"A", "B"}
    a = res["conditions"]["A"]["mean"]
    assert a["queries_analyzed"] > 0 and a["subplans_total"] >= a["subplans_distinct"] > 0
    assert a["duplicate_pct"] > 0  # parallel attempts issue the same queries
    assert a["cross_attempt_shared_pct"] > 0
    assert main(["subplans", "--run", str(run_dir), "--db", str(db)]) == 0
    assert "| sub-plan duplicate % |" in capsys.readouterr().out
