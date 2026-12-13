"""Phase 10 acceptance: semantic guards (engine/guards.py), engine + ToolBox integration.
Contracts: docs/DECISIONS.md "Phase 10 contracts". Principle: when unsure, stay silent."""

from __future__ import annotations

import datetime as dt
import json

import pyarrow as pa
import pytest

from ukaidb.agents.tools import ToolBox
from ukaidb.engine import guards as guards_mod
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.guards import Catalog, Check, check_sql

SPEC = {
    "version": 1,
    "reporting_timezone": "America/New_York",
    "fiscal_year_start_month": 7,
    "definitions": {"net_revenue": "Net line amounts of non-cancelled orders, in USD."},
    "tables": {
        "orders": {
            "description": "orders",
            "grain": "one row per order",
            "primary_key": ["order_key"],
            "columns": {
                c: c
                for c in (
                    "order_key",
                    "customer_key",
                    "store_key",
                    "order_ts",
                    "status",
                    "currency_code",
                    "shipping_fee",
                )
            },
        },
        "order_lines": {
            "description": "order lines",
            "grain": "one row per order line",
            "primary_key": ["order_key", "line_number"],
            "columns": {
                c: c
                for c in (
                    "order_key",
                    "line_number",
                    "product_key",
                    "quantity",
                    "unit_price",
                    "gross_amount",
                    "net_amount",
                    "amount",
                )
            },
        },
        "refunds": {
            "description": "refunds",
            "grain": "one row per refund",
            "primary_key": ["refund_key"],
            "columns": {
                c: c
                for c in ("refund_key", "order_key", "line_number", "refund_amount", "refund_ts")
            },
        },
        "currency_rates": {
            "description": "daily rates",
            "grain": "one row per currency per day",
            "primary_key": ["currency_code", "rate_date"],
            "columns": {c: c for c in ("currency_code", "rate_date", "rate_to_usd")},
        },
        "customer_history": {
            "description": "segment history",
            "grain": "one row per customer per segment interval",
            "primary_key": ["customer_key", "valid_from"],
            "columns": {c: c for c in ("customer_key", "segment", "valid_from", "valid_to")},
        },
        "products": {
            "description": "products",
            "grain": "one row per product",
            "primary_key": ["product_key"],
            "columns": {c: c for c in ("product_key", "category", "brand")},
        },
    },
    "scd": {
        "customer_history": {
            "key": ["customer_key"],
            "valid_from": "valid_from",
            "valid_to": "valid_to",
        }
    },
    "required_filters": [
        {
            "column": "orders.status",
            "measures": [
                "order_lines.net_amount",
                "order_lines.gross_amount",
                "orders.shipping_fee",
            ],
            "description": "exclude cancelled orders",
        }
    ],
    "money": {
        "columns": [
            "order_lines.net_amount",
            "order_lines.gross_amount",
            "orders.shipping_fee",
            "refunds.refund_amount",
        ],
        "currency_column": "orders.currency_code",
        "rates_table": "currency_rates",
    },
    "deprecated": {"order_lines.amount": "order_lines.net_amount"},
}

CAT = Catalog.from_dict(SPEC)

LO = "FROM order_lines l JOIN orders o ON o.order_key = l.order_key"
OK_STATUS = "o.status <> 'cancelled'"
USD_JOIN = (
    "JOIN currency_rates r ON r.currency_code = o.currency_code "
    "AND r.rate_date = CAST(o.order_ts AS DATE)"
)


def names(sql: str) -> set[str]:
    return {c.check for c in check_sql(sql, CAT)}


# ---------- catalog ----------


def test_catalog_hash_is_canonical():
    reordered = json.loads(json.dumps(SPEC, sort_keys=True))
    assert Catalog.from_dict(reordered).hash == CAT.hash
    assert len(CAT.hash) == 16 and int(CAT.hash, 16) >= 0
    changed = json.loads(json.dumps(SPEC))
    changed["deprecated"] = {}
    assert Catalog.from_dict(changed).hash != CAT.hash


def test_catalog_describe_is_deterministic_and_complete():
    text = CAT.describe()
    assert text == Catalog.from_dict(json.loads(json.dumps(SPEC))).describe()
    for needle in ("order_lines", "net_revenue", "status", "currency_rates", "amount"):
        assert needle in text
    assert "net_amount" in text  # the deprecation names its replacement


def test_catalog_load(tmp_path):
    p = tmp_path / "cat.json"
    p.write_text(json.dumps(SPEC))
    assert Catalog.load(p).hash == CAT.hash


# ---------- check shape ----------


def test_check_shape_and_order():
    out = check_sql(f"SELECT sum(o.shipping_fee), sum(l.amount) {LO}", CAT)
    assert all(isinstance(c, Check) and c.severity == "warn" for c in out)
    d = out[0].to_dict()
    assert set(d) == {"check", "severity", "message", "hint", "evidence"}
    assert isinstance(d["evidence"], dict) and d["message"] and d["hint"]
    keys = [(c.check, c.message) for c in out]
    assert keys == sorted(keys)
    assert {"fanout", "deprecated_column", "required_filter", "currency_mix"} <= {
        c.check for c in out
    }


@pytest.mark.parametrize("sql", ["", "SELEC sum(", "not sql at all", "SELECT 1; DROP x"])
def test_unparseable_or_odd_sql_is_silent(sql):
    assert check_sql(sql, CAT) == []


def test_plain_queries_are_silent():
    for sql in (
        "SELECT 1",
        "SELECT count(*) FROM order_lines",
        "SELECT * FROM orders LIMIT 5",
        "SELECT max(net_amount), min(net_amount) FROM order_lines",
        "SELECT DISTINCT status FROM orders",
        "SELECT category, count(*) FROM products GROUP BY category",
    ):
        assert check_sql(sql, CAT) == [], sql


# ---------- required_filter ----------


def test_required_filter_fires_without_status_predicate():
    assert "required_filter" in names("SELECT sum(net_amount) FROM order_lines")
    assert "required_filter" in names(f"SELECT sum(l.net_amount) {LO}")
    assert "required_filter" in names("SELECT avg(shipping_fee) FROM orders")


def test_required_filter_satisfied_anywhere():
    for sql in (
        f"SELECT sum(l.net_amount) {LO} WHERE {OK_STATUS}",
        f"SELECT sum(l.net_amount) FROM order_lines l JOIN orders o "
        f"ON o.order_key = l.order_key AND {OK_STATUS}",
        "SELECT sum(net_amount) FROM order_lines WHERE order_key IN "
        "(SELECT order_key FROM orders WHERE status = 'shipped')",
        "SELECT sum(shipping_fee) FROM orders WHERE status IN ('placed', 'shipped')",
    ):
        assert "required_filter" not in names(sql), sql


def test_required_filter_ignores_non_measures():
    assert "required_filter" not in names("SELECT sum(quantity) FROM order_lines")
    assert "required_filter" not in names("SELECT count(*) FROM order_lines")


# ---------- currency_mix ----------


def test_currency_mix_fires_on_raw_local_sums():
    assert "currency_mix" in names("SELECT sum(net_amount) FROM order_lines")
    assert "currency_mix" in names(f"SELECT avg(l.net_amount) {LO} WHERE {OK_STATUS}")
    assert "currency_mix" in names("SELECT sum(refund_amount) FROM refunds")


def test_currency_mix_satisfied_by_rates_or_single_currency():
    for sql in (
        f"SELECT sum(l.net_amount * r.rate_to_usd) {LO} {USD_JOIN}",
        f"SELECT sum(l.net_amount) {LO} WHERE o.currency_code = 'USD'",
        f"SELECT sum(l.net_amount) {LO} WHERE o.currency_code IN ('EUR')",
        "SELECT count(net_amount) FROM order_lines",
        "SELECT max(net_amount) FROM order_lines",
    ):
        assert "currency_mix" not in names(sql), sql


# ---------- deprecated_column ----------


def test_deprecated_column_any_reference():
    out = [c for c in check_sql("SELECT l.amount FROM order_lines l LIMIT 5", CAT)]
    dep = [c for c in out if c.check == "deprecated_column"]
    assert dep and "net_amount" in dep[0].hint
    assert "deprecated_column" in names("SELECT sum(amount) FROM order_lines")
    assert "deprecated_column" in names("SELECT order_key FROM order_lines WHERE amount > 10")


def test_deprecated_column_not_fooled_by_output_alias():
    assert "deprecated_column" not in names("SELECT net_amount AS amount FROM order_lines")
    assert "deprecated_column" not in names("SELECT shipping_fee FROM orders")


# ---------- fanout ----------


def test_fanout_order_grain_measure_over_lines():  # T3
    assert "fanout" in names(
        "SELECT sum(o.shipping_fee) FROM orders o JOIN order_lines l ON l.order_key = o.order_key"
    )


def test_no_fanout_when_other_side_pk_covered():
    assert "fanout" not in names(f"SELECT sum(l.net_amount) {LO} WHERE {OK_STATUS}")
    assert "fanout" not in names(f"SELECT sum(l.net_amount * r.rate_to_usd) {LO} {USD_JOIN}")
    assert "fanout" not in names("SELECT sum(shipping_fee) FROM orders")


def test_fanout_line_measure_over_refunds():  # T2
    sql = (
        "SELECT sum(l.net_amount) - sum(r.refund_amount) FROM order_lines l "
        "LEFT JOIN refunds r ON r.order_key = l.order_key AND r.line_number = l.line_number"
    )
    out = [c for c in check_sql(sql, CAT) if c.check == "fanout"]
    assert out and "net_amount" in json.dumps(out[0].evidence)


def test_no_fanout_when_refunds_pre_aggregated():
    sub = (
        "(SELECT order_key, line_number, sum(refund_amount) AS total FROM refunds "
        "GROUP BY order_key, line_number)"
    )
    sql = (
        f"SELECT sum(l.net_amount) - coalesce(sum(r.total), 0) FROM order_lines l "
        f"LEFT JOIN {sub} r ON r.order_key = l.order_key AND r.line_number = l.line_number"
    )
    assert "fanout" not in names(sql)
    cte = (
        "WITH r AS (SELECT order_key, line_number, sum(refund_amount) AS total FROM refunds "
        "GROUP BY order_key, line_number) "
        "SELECT sum(l.net_amount) FROM order_lines l JOIN r "
        "ON r.order_key = l.order_key AND r.line_number = l.line_number"
    )
    assert "fanout" not in names(cte)


def test_fanout_scd_without_as_of():  # T5
    sql = (
        f"SELECT h.segment, sum(l.net_amount) {LO} "
        "JOIN customer_history h ON h.customer_key = o.customer_key GROUP BY h.segment"
    )
    assert "fanout" in names(sql)


def test_no_fanout_scd_as_of_in_on_or_where():
    as_of = "o.order_ts >= h.valid_from AND (h.valid_to IS NULL OR o.order_ts < h.valid_to)"
    in_on = (
        f"SELECT h.segment, sum(l.net_amount) {LO} JOIN customer_history h "
        f"ON h.customer_key = o.customer_key AND {as_of} GROUP BY h.segment"
    )
    in_where = (
        f"SELECT h.segment, sum(l.net_amount) {LO} JOIN customer_history h "
        f"ON h.customer_key = o.customer_key WHERE {as_of} GROUP BY h.segment"
    )
    assert "fanout" not in names(in_on)
    assert "fanout" not in names(in_where)


def test_fanout_silent_when_unsure_or_distinct():
    unknown_key = (
        "SELECT sum(o.shipping_fee) FROM orders o JOIN "
        "(SELECT l.order_key, p.category FROM order_lines l "
        "JOIN products p ON p.product_key = l.product_key) x ON x.order_key = o.order_key"
    )
    assert "fanout" not in names(unknown_key)
    assert "fanout" not in names(
        "SELECT count(DISTINCT o.order_key) FROM orders o "
        "JOIN order_lines l ON l.order_key = o.order_key"
    )


def test_fanout_preserved_relation_rule():
    # lines is preserved (lines->orders->rates are all many-to-one), so converting is fine
    sql = f"SELECT sum(l.net_amount * r.rate_to_usd) {LO} {USD_JOIN} WHERE {OK_STATUS}"
    assert "fanout" not in names(sql)
    # orders is not preserved once lines join in; a rate-only aggregate is not preserved either
    assert "fanout" in names(f"SELECT sum(o.shipping_fee * r.rate_to_usd) {LO} {USD_JOIN}")


def test_derived_single_table_inherits_pk():
    sql = (
        "SELECT sum(l.net_amount) FROM order_lines l JOIN "
        f"(SELECT * FROM orders WHERE {OK_STATUS.replace('o.', '')}) o ON o.order_key = l.order_key"
    )
    assert "fanout" not in names(sql)


# ---------- engine integration ----------


def _tables() -> dict[str, pa.Table]:
    ts = dt.datetime(2024, 1, 5, 12)
    return {
        "orders": pa.table(
            {
                "order_key": [1, 2],
                "customer_key": [10, 10],
                "store_key": [1, 1],
                "order_ts": [ts, ts],
                "status": ["shipped", "cancelled"],
                "currency_code": ["USD", "EUR"],
                "shipping_fee": [5.0, 7.0],
            }
        ),
        "order_lines": pa.table(
            {
                "order_key": [1, 1, 2],
                "line_number": [1, 2, 1],
                "product_key": [1, 2, 1],
                "quantity": [1, 2, 1],
                "unit_price": [10.0, 5.0, 8.0],
                "gross_amount": [10.0, 10.0, 8.0],
                "net_amount": [9.0, 10.0, 8.0],
                "amount": [11.0, 12.0, 9.0],
            }
        ),
    }


T3_SQL = "SELECT sum(o.shipping_fee) FROM orders o JOIN order_lines l ON l.order_key = o.order_key"


def _engine(tmp_path, guards=None) -> AgentEngine:
    e = AgentEngine(state_dir=tmp_path, guards=guards)
    for n, t in _tables().items():
        e.load_table(n, t)
    return e


def test_engine_guards_off_by_default(tmp_path):
    e = _engine(tmp_path)
    s = e.session("a")
    res = e.run(s, T3_SQL)
    assert res.checks is None
    assert e.read_log()[-1]["checks"] is None
    e.close()


def test_engine_guards_on_reports_and_logs(tmp_path):
    e = _engine(tmp_path, guards=CAT)
    s = e.session("a")
    n0 = len(e.read_log())
    res = e.run(s, T3_SQL)
    assert len(e.read_log()) == n0 + 1  # still one log row per run()
    assert "fanout" in {c["check"] for c in res.checks}
    row = e.read_log()[-1]
    assert json.loads(row["checks"]) == res.checks
    assert isinstance(row["guard_ms"], float) and row["guard_ms"] >= 0
    assert res.extra["guard_ms"] == row["guard_ms"]
    clean = e.run(s, "SELECT count(*) FROM orders")
    assert clean.checks == [] and json.loads(e.read_log()[-1]["checks"]) == []
    e.close()


def test_guards_never_change_results_or_caching(tmp_path):
    off = _engine(tmp_path / "off")
    on = _engine(tmp_path / "on", guards=CAT)
    so, sn = off.session("a"), on.session("a")
    r_off, r_on = off.run(so, T3_SQL), on.run(sn, T3_SQL)
    assert r_off.table.equals(r_on.table) and r_off.outcome == r_on.outcome == "executed"
    again = on.run(sn, T3_SQL)
    assert again.outcome == "cache_hit" and again.checks == r_on.checks
    assert r_off.provenance.fp_exact == r_on.provenance.fp_exact  # cache keys unchanged
    off.close()
    on.close()


def test_guards_settable_after_construction(tmp_path):
    e = _engine(tmp_path)
    e.guards = CAT
    assert e.run(e.session("a"), T3_SQL).checks
    e.close()


def test_guard_failure_never_fails_the_query(tmp_path, monkeypatch):
    """The engine must call guards via the module attribute `guards.check_sql`."""

    def boom(sql, catalog):
        raise RuntimeError("guard bug")

    monkeypatch.setattr(guards_mod, "check_sql", boom)
    e = _engine(tmp_path, guards=CAT)
    res = e.run(e.session("a"), T3_SQL)
    assert res.table.num_rows == 1 and res.checks == []
    assert e.read_log()[-1]["checks"] == "[]"
    e.close()


# ---------- ToolBox ----------


def test_toolbox_catalog_in_schema_and_checks_key(tmp_path):
    plain = _engine(tmp_path / "d")
    tb = ToolBox(plain, plain.session("a"), catalog=CAT)
    assert tb.schema()["catalog"] == CAT.describe()
    assert "checks" not in tb.run_query(T3_SQL)  # guards off: output shape unchanged
    assert "catalog" not in ToolBox(plain, plain.session("b")).schema()
    plain.close()

    g = _engine(tmp_path / "g", guards=CAT)
    tbg = ToolBox(g, g.session("a"), catalog=CAT)
    out = tbg.run_query(T3_SQL)
    assert out["status"] == "ok" and "fanout" in {c["check"] for c in out["checks"]}
    assert tbg.run_query("SELECT count(*) FROM orders")["checks"] == []
    g.close()


def test_toolbox_receipt(tmp_path):
    g = _engine(tmp_path, guards=CAT)
    tb = ToolBox(g, g.session("a"), catalog=CAT)
    tb.run_query("SELECT count(*) FROM orders")
    q1 = tb.last_query_id
    tb.run_query(T3_SQL)
    q2 = tb.last_query_id
    rc = tb.receipt()
    assert rc["query_ids"] == [q1, q2]
    assert set(rc["snapshots"]) == {q1, q2} and all(rc["snapshots"].values())
    assert rc["catalog_hash"] == CAT.hash
    assert {"query_id": q2, "check": "fanout"} in rc["checks"]
    assert all(c["query_id"] != q1 for c in rc["checks"])
    g.close()
    plain = _engine(tmp_path / "p")
    assert ToolBox(plain, plain.session("a")).receipt()["catalog_hash"] is None
    plain.close()


# ---------- the real commerce tasks and catalog ----------


def test_commerce_tasks_against_real_catalog():
    from ukaidb.bench import commerce

    cat = Catalog.load(commerce.CATALOG_PATH)
    for t in json.loads(commerce.TASKS_PATH.read_text()):
        ref = check_sql(t["reference_sql"], cat)
        assert ref == [], f"{t['id']}: reference_sql warns {[c.check for c in ref]}"
        if t["expected_check"]:
            got = {c.check for c in check_sql(t["naive_sql"], cat)}
            assert t["expected_check"] in got, f"{t['id']}: naive_sql missed {got}"
