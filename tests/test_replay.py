"""Derivation-cache replay study: derivability rule, verification and end-to-end counts."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pyarrow as pa
import pytest

from ukaidb.bench import replay as R
from ukaidb.engine.fingerprint import fingerprint
from ukaidb.engine.log import QueryLog


@pytest.fixture()
def con():
    c = duckdb.connect(":memory:")
    c.execute(
        "CREATE TABLE t AS SELECT i AS id, i % 5 AS g, (i * 7) % 11 AS v, "
        "TIMESTAMP '2024-01-01 00:00:00' + to_hours(i) AS ts FROM range(60) r(i)"
    )
    yield c
    c.close()


def _table(con, sql: str) -> pa.Table:
    return con.sql(sql).to_arrow_table()


def derive(con, q_sql: str, c_sql: str):
    """(verdict, reason): verdict is derived_* or None when not derivable."""
    q, c = R.analyze(q_sql), R.analyze(c_sql)
    assert q.ok and c.ok, (q.reason, c.reason)
    if q.core_key != c.core_key:
        return None, "core differs"
    mapping, why = R.check_derivable(q, c)
    if mapping is None:
        return None, why
    actual = _table(con, q_sql)
    rw = R.build_rewrite(q, c, mapping, actual.column_names)
    derived = R.run_rewrite(rw, _table(con, c_sql))
    return R.verify(q, derived, actual), None


def test_rename_only_derives(con):
    v, _ = derive(
        con,
        "SELECT g AS grp, count(*) AS cnt FROM t GROUP BY g ORDER BY g",
        "SELECT g AS k, count(*) AS n FROM t GROUP BY g ORDER BY g",
    )
    assert v == "derived_ok"


def test_column_subset(con):
    v, _ = derive(
        con,
        "SELECT g, sum(v) AS s FROM t GROUP BY g ORDER BY s DESC, g",
        "SELECT g, count(*) AS n, sum(v) AS s, avg(v) AS a FROM t GROUP BY g",
    )
    assert v == "derived_ok"


def test_limit_smaller_same_order(con):
    v, _ = derive(
        con,
        "SELECT id, v FROM t ORDER BY id DESC LIMIT 5",
        "SELECT id, v, g FROM t ORDER BY id DESC LIMIT 10",
    )
    assert v == "derived_ok"


def test_limit_larger_not_derivable(con):
    v, why = derive(
        con,
        "SELECT id FROM t ORDER BY id LIMIT 10",
        "SELECT id FROM t ORDER BY id LIMIT 5",
    )
    assert v is None and why.startswith("limit/order")


def test_limit_different_order_not_derivable(con):
    v, why = derive(
        con,
        "SELECT id FROM t ORDER BY id DESC LIMIT 3",
        "SELECT id FROM t ORDER BY id LIMIT 5",
    )
    assert v is None and why.startswith("limit/order")


def test_different_where_not_derivable(con):
    v, why = derive(
        con,
        "SELECT id FROM t WHERE v > 3",
        "SELECT id FROM t WHERE v > 2",
    )
    assert v is None and why == "core differs"


def test_select_not_subset(con):
    v, why = derive(con, "SELECT id, v FROM t", "SELECT id FROM t")
    assert v is None and why.startswith("select not subset")


def test_group_by_positional_same_core():
    a = R.analyze("SELECT g, count(*) AS n FROM t GROUP BY 1")
    b = R.analyze("SELECT g, count(*) AS n FROM t GROUP BY g")
    c = R.analyze("SELECT g, count(*) AS n FROM t GROUP BY ALL")
    assert a.core_key == b.core_key == c.core_key
    d = R.analyze("SELECT g % 2 AS h, count(*) AS n FROM t GROUP BY h")
    e = R.analyze("SELECT g % 2, count(*) AS n FROM t GROUP BY 1")
    assert d.core_key == e.core_key
    assert d.core_key != a.core_key


def test_unsupported_shapes():
    assert R.analyze("SELECT a FROM t UNION SELECT a FROM t").reason
    assert R.analyze("SELECT row_number() OVER () FROM t").reason
    assert R.analyze("SELECT DISTINCT ON (g) g, v FROM t").reason
    assert R.analyze("SELECT * FROM t").reason


def test_extract_vs_hour_synonym(con):
    v, _ = derive(
        con,
        "SELECT hour(ts) AS h, count(*) AS n FROM t GROUP BY 1",
        "SELECT extract(hour FROM ts) AS hh, count(*) AS c, sum(v) AS s FROM t GROUP BY 1",
    )
    assert v == "derived_ok"


def test_tie_at_cutoff_is_tie_not_wrong(con):
    # many rows tie on g; any LIMIT cut among ties is a valid answer
    q = R.analyze("SELECT g, id FROM t ORDER BY g LIMIT 7")
    actual = _table(con, "SELECT g, id FROM t ORDER BY g, id DESC LIMIT 7")
    derived = _table(con, "SELECT g, id FROM t ORDER BY g, id LIMIT 7")
    assert R.verify(q, derived, actual) == "derived_tie"


def test_wrong_values_detected(con):
    q = R.analyze("SELECT id FROM t ORDER BY id LIMIT 3")
    actual = _table(con, "SELECT id FROM t ORDER BY id LIMIT 3")
    bad = _table(con, "SELECT id + 1 AS id FROM t ORDER BY id LIMIT 3")
    assert R.verify(q, bad, actual) == "derived_wrong"


# --- end to end -----------------------------------------------------------------------------


def _write_run(tmp_path: Path, con, queries: list[str]) -> Path:
    seed = tmp_path / "run" / "A" / "seed0"
    log = QueryLog(seed)
    for i, sql in enumerate(queries):
        tbl = _table(con, sql)
        qid = f"q{i}"
        ref = log.write_result(qid, tbl)
        log.append(
            {
                "ts": 1000.0 + i,
                "query_id": qid,
                "agent_id": f"a{i % 2}",
                "task_id": "T",
                "sql": sql,
                "fp_exact": fingerprint(sql).exact,
                "cacheable": True,
                "outcome": "executed",
                "actual_scan_rows": 100,
                "rows_returned": tbl.num_rows,
                "result_ref": ref,
            }
        )
    log.close()
    return tmp_path / "run"


def test_end_to_end_counts(tmp_path, con, capsys):
    queries = [
        "SELECT g, count(*) AS n, sum(v) AS s FROM t GROUP BY g ORDER BY g",  # miss
        "SELECT g, count(*) AS n, sum(v) AS s FROM t GROUP BY g ORDER BY g",  # exact
        "SELECT g AS grp, sum(v) AS total FROM t GROUP BY 1 ORDER BY 1",  # derived (subset)
        "SELECT id FROM t ORDER BY id LIMIT 10",  # miss
        "SELECT id FROM t ORDER BY id LIMIT 4",  # derived (limit)
        "SELECT id FROM t ORDER BY id LIMIT 20",  # miss (limit larger)
        "SELECT id FROM t WHERE v > 3 ORDER BY id LIMIT 4",  # miss (WHERE differs)
    ]
    run = _write_run(tmp_path, con, queries)
    res = R.replay_run(run, ["A"])["A"]
    m = res["mean"]
    assert res["seeds"] == 1
    assert m["queries"] == 7
    assert m["exact"] == 1
    assert (m["derived_ok"], m["derived_tie"], m["derived_wrong"]) == (2, 0, 0)
    assert m["miss"] == 4
    assert m["scan_saved_exact"] == 100 and m["scan_saved_derived"] == 200
    assert m["scan_total"] == 700
    assert res["derived_wrong"] == []
    reasons = dict(res["reasons_top10"])
    assert reasons["same core, limit/order mismatch (Q limit larger or absent)"] == 1
    assert reasons["core differs only in WHERE"] == 1
    assert "exact %" in R.format_markdown({"A": res})


def test_cli_json(tmp_path, con, capsys):
    from ukaidb.bench.__main__ import main

    run = _write_run(tmp_path, con, ["SELECT id FROM t LIMIT 3", "SELECT id FROM t LIMIT 3"])
    assert main(["replay", "--run", str(run), "--condition", "A", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["A"]["mean"]["exact"] == 1
