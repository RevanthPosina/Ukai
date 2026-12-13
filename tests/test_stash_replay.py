"""Phase 8D: stash replay arithmetic on a hand-made log (no database)."""

from __future__ import annotations

import json

from ukaidb.bench.legacy import stash_replay as SR


def row(ts, shape, est, actual, snap="s1"):
    return {
        "ts": ts,
        "outcome": "executed",
        "fp_shape": shape,
        "snapshot_ids": snap,
        "est_scan_rows": est,
        "actual_scan_rows": actual,
    }


def test_stash_needs_min_prior_and_same_snapshot():
    rows = [row(i, "x", 100, 10) for i in range(3)] + [row(3, "x", 100, 10, snap="s2")]
    a = SR.analyze_stream(rows)
    assert a["covered"] == 0  # the 4th has a different snapshot
    a = SR.analyze_stream([row(i, "x", 100, 10) for i in range(5)])
    assert a["covered"] == 2 and a["stash_err"] == [0.0, 0.0] and a["planner_err"] == [9.0, 9.0]


def test_new_rejections_split_correct_and_wrong():
    hist = [row(i, "y", 900_000, 6_000_000) for i in range(3)]
    a = SR.analyze_stream(hist + [row(9, "y", 900_000, 6_000_000), row(10, "y", 900_000, 500)])
    cap = a["caps"][1_000_000]
    assert cap == {"planner_admits_stash_rejects_correct": 1, "wrong": 1}


def test_run_over_dirs(tmp_path):
    d = tmp_path / "r" / "A" / "seed0"
    d.mkdir(parents=True)
    rows = [row(i, "z", 50, 10) for i in range(6)] + [{"outcome": "cache_hit", "ts": 9}]
    (d / "query_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    rep = SR.run([tmp_path / "r"], ("A",))
    assert rep["streams"] == 1 and rep["covered"] == 3
    assert rep["stash_p90"] == 0.0 and rep["planner_p90"] == 4.0
    # every covered row repeats earlier exact SQL (a cache would serve it): no verdict
    assert rep["covered_new_sql"] == 0 and rep["ship"] is False
    assert "INSUFFICIENT DATA" in SR.format_report(rep)


def test_verdict_uses_new_sql_rows(tmp_path):
    d = tmp_path / "r" / "A" / "seed0"
    d.mkdir(parents=True)
    rows = [row(i, "z", 50, 10) for i in range(3)]
    rows += [dict(row(10 + i, "z", 50, 10), fp_exact=f"e{i}") for i in range(SR.MIN_VERDICT_ROWS)]
    (d / "query_log.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    rep = SR.run([tmp_path / "r"], ("A",))
    assert rep["covered_new_sql"] == SR.MIN_VERDICT_ROWS and rep["verdict"] == "SHIP"
