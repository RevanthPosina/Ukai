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


# --- "filter" and "rollup" rules ------------------------------------------------------------


@pytest.fixture()
def ncon():
    c = duckdb.connect(":memory:")
    c.execute(
        "CREATE TABLE u AS SELECT i AS id, i % 4 AS g, i % 3 AS h, "
        "CASE WHEN i % 7 = 0 THEN NULL ELSE (i * 7) % 11 + 0.5 END AS v, "
        "TIMESTAMP '2024-01-01 00:00:00' + to_days(i) AS ts FROM range(80) r(i)"
    )
    yield c
    c.close()


def plan_run(con, planner, q_sql: str, c_sql: str):
    """verdict (derived_*) if the planner derives Q from C, else the planner's str/None."""
    q, c = R.analyze(q_sql), R.analyze(c_sql)
    assert q.ok and c.ok, (q.reason, c.reason)
    plan = planner(q, c)
    if not isinstance(plan, R.Plan):
        return plan
    actual = _table(con, q_sql)
    derived = R.run_rewrite(plan.build(actual.column_names), _table(con, c_sql))
    return R.verify(q, derived, actual, R.TOLERANCE[plan.rule])


C_FINE = (
    "SELECT g, h, count(*) AS n, count(v) AS cv, sum(v) AS sv, min(v) AS lo, max(v) AS hi "
    "FROM u GROUP BY g, h"
)


def test_rollup_count_sum_min_max_avg(ncon):
    q = (
        "SELECT g, count(*) AS n, count(v) AS cv, sum(v) AS s, min(v) AS lo, max(v) AS hi, "
        "avg(v) AS a FROM u GROUP BY g ORDER BY g"
    )
    assert plan_run(ncon, R.plan_rollup, q, C_FINE) == "derived_ok"


def test_rollup_global_aggregate(ncon):
    q = "SELECT count(*) AS n, sum(v) AS s, avg(v) AS a FROM u"
    assert plan_run(ncon, R.plan_rollup, q, C_FINE) == "derived_ok"


def test_rollup_avg_needs_count_of_x(ncon):
    # count(*) over-counts NULL rows of v, so avg(v) must not be rebuilt from it
    c = "SELECT g, h, count(*) AS n, sum(v) AS sv FROM u GROUP BY g, h"
    q = "SELECT g, avg(v) AS a FROM u GROUP BY g"
    res = plan_run(ncon, R.plan_rollup, q, c)
    assert isinstance(res, str) and "avg" in res


def test_rollup_count_distinct_not_derivable(ncon):
    c = "SELECT g, h, count(DISTINCT v) AS d FROM u GROUP BY g, h"
    q = "SELECT g, count(DISTINCT v) AS d FROM u GROUP BY g"
    res = plan_run(ncon, R.plan_rollup, q, c)
    assert isinstance(res, str) and "DISTINCT" in res


def test_rollup_expression_over_aggregates_not_derivable(ncon):
    q = "SELECT g, 100.0 * sum(v) / count(*) AS pct FROM u GROUP BY g"
    res = plan_run(ncon, R.plan_rollup, q, C_FINE)
    assert isinstance(res, str) and "expression over aggregates" in res


def test_rollup_same_keys_not_a_rollup(ncon):
    q = "SELECT g, h, sum(v) AS s FROM u GROUP BY g, h"
    assert plan_run(ncon, R.plan_rollup, q, C_FINE) is None


def test_rollup_global_count_over_empty_cache_is_zero(ncon):
    c = "SELECT g, count(*) AS n FROM u WHERE id < 0 GROUP BY g"
    q = "SELECT count(*) AS n FROM u WHERE id < 0"
    assert _table(ncon, c).num_rows == 0
    plan = R.plan_rollup(R.analyze(q), R.analyze(c))
    assert isinstance(plan, R.Plan)
    actual = _table(ncon, q)
    derived = R.run_rewrite(plan.build(actual.column_names), _table(ncon, c))
    assert derived.to_pylist() == [{"n": 0}] == actual.to_pylist()


def test_filter_on_group_key_of_aggregated_c(ncon):
    c = "SELECT g, count(*) AS n, sum(v) AS s FROM u GROUP BY g"
    q = "SELECT g, count(*) AS n FROM u WHERE g >= 2 AND g <> 3 GROUP BY g ORDER BY g"
    assert plan_run(ncon, R.plan_filter, q, c) == "derived_ok"


def test_filter_on_non_output_column_not_derivable(ncon):
    res = plan_run(ncon, R.plan_filter, "SELECT id FROM u WHERE g = 1", "SELECT id, v FROM u")
    assert isinstance(res, str) and "not on C output columns" in res


def test_filter_on_non_key_of_aggregated_c_not_derivable(ncon):
    c = "SELECT date_trunc('month', ts) AS m, count(*) AS n FROM u GROUP BY 1"
    q = (
        "SELECT date_trunc('month', ts) AS m, count(*) AS n FROM u "
        "WHERE ts >= '2024-02-01' GROUP BY 1"
    )
    res = plan_run(ncon, R.plan_filter, q, c)
    assert isinstance(res, str) and "group keys" in res


def test_filter_non_aggregated_c(ncon):
    c = "SELECT id, g, v FROM u WHERE id > 5"
    q = "SELECT id, v FROM u WHERE id > 5 AND g = 2 AND v IS NOT NULL ORDER BY id DESC"
    assert plan_run(ncon, R.plan_filter, q, c) == "derived_ok"


def test_filter_plus_rollup(ncon):
    q = "SELECT g, sum(v) AS s, count(*) AS n FROM u WHERE h = 1 GROUP BY g ORDER BY g"
    assert plan_run(ncon, R.plan_filter_rollup, q, C_FINE) == "derived_ok"
    assert plan_run(ncon, R.plan_filter, q, C_FINE) is None


def test_rule_precedence_and_per_rule_counts(tmp_path, ncon):
    queries = [
        C_FINE,
        "SELECT g, sum(v) AS s FROM u GROUP BY g",  # rollup
        "SELECT g, sum(v) AS s FROM u WHERE h = 1 GROUP BY g",  # filter+rollup
        "SELECT g, h, count(*) AS n FROM u WHERE h = 2 GROUP BY g, h",  # filter
    ]
    run = _write_run(tmp_path, ncon, queries)
    res = R.replay_run(run, ["A"])["A"]
    rules = res["mean"]["rules"]
    assert [rules[r]["ok"] for r in R.RULES] == [0, 1, 1, 1]
    assert res["derived_wrong"] == []
    assert res["mean"]["miss"] == 1 and res["mean"]["miss_project_only"] == 4
