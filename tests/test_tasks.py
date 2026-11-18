from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from ukaidb.bench import datasets
from ukaidb.bench.checker import check

BENCH = Path(datasets.__file__).parent
DB = Path("data/real.duckdb")
TASKS = json.loads((BENCH / "tasks.json").read_text())
GT = json.loads((BENCH / "ground_truth.json").read_text())


def test_forty_unique_tasks():
    ids = [t["id"] for t in TASKS]
    assert len(ids) == 40 and len(set(ids)) == 40


def test_splits_and_datasets():
    assert Counter(t["split"] for t in TASKS) == {"dev": 20, "heldout": 10, "open": 10}
    by = Counter(t["dataset"] for t in TASKS)
    assert set(by) == {"taxi", "hits"} and by["taxi"] >= 18 and by["hits"] >= 8
    for split in ("dev", "heldout", "open"):
        assert {t["dataset"] for t in TASKS if t["split"] == split} == {"taxi", "hits"}


def test_task_shape():
    for t in TASKS:
        assert {"id", "split", "dataset", "question", "reference_sql", "answer"} <= set(t)
        a = t["answer"]
        assert a["kind"] in ("scalar", "rows")
        assert isinstance(a["ordered"], bool)
        if t["split"] == "open":  # vaguer questions: one scalar key fact, up to 2% slack
            assert a["kind"] == "scalar" and 0 <= a["rel_tol"] <= 0.02 and a["abs_tol"] <= 0.01
        else:
            assert a["rel_tol"] == 0.001 and a["abs_tol"] == 0.01
        assert t["question"].strip() and t["reference_sql"].strip()
        assert t["dataset"] in t["reference_sql"]


def test_every_task_has_ground_truth():
    assert set(GT["answers"]) == {t["id"] for t in TASKS}
    for t in TASKS:
        ans = GT["answers"][t["id"]]
        if t["answer"]["kind"] == "scalar":
            assert ans is not None and not isinstance(ans, list)
        else:
            assert isinstance(ans, list) and 0 < len(ans) <= 10
            assert any(c is not None for r in ans for c in r)


def test_ground_truth_metadata():
    assert GT["duckdb_version"]
    if Path("data/raw/SHA256SUMS").exists():  # absent on CI and fresh clones
        assert GT["data_sha256"] == datasets.data_fingerprint()
    assert all(len(v) == 64 for v in GT["data_sha256"].values())


def test_ground_truth_passes_its_own_checker():
    for t in TASKS:
        assert check(t, GT["answers"][t["id"]]).correct, t["id"]


@pytest.mark.real_data
def test_reference_sql_matches_ground_truth_on_db():
    if not DB.exists():
        pytest.skip("data/real.duckdb missing; run python -m ukaidb.bench.datasets")
    import duckdb

    con = duckdb.connect(str(DB), read_only=True)
    try:
        for t in TASKS:
            got = datasets.run_reference(con, t)
            r = check(t, got)
            assert r.correct, f"{t['id']}: {r.reason}"
    finally:
        con.close()


def test_open_task_grading_is_strict_on_ids_and_loose_on_rates():
    by = {t["id"]: t for t in TASKS}
    assert check(by["O01"], "132").correct and check(by["O01"], [[132.0]]).correct
    assert not check(by["O01"], 138).correct
    assert check(by["O03"], "2024-03-09").correct and not check(by["O03"], "2024-03-14").correct
    assert check(by["O02"], 19.1).correct and not check(by["O02"], 17.0).correct
    assert check(by["O05"], 4.15).correct and not check(by["O05"], 3.9).correct
