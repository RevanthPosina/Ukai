"""Phase 10 acceptance: commerce warehouse overlay, trap tasks, ground truth.
Offline: synthetic base (base=None). Contracts: docs/DECISIONS.md "Phase 10 contracts"."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pytest

from ukaidb.bench import checker, commerce
from ukaidb.bench.datasets import json_safe
from ukaidb.engine.api import AgentEngine

N_ORDERS = 3000
TRAPS = [f"T{i}" for i in range(1, 9)]
EXPECTED_CHECK = {
    "T1": "required_filter",
    "T2": "fanout",
    "T3": "fanout",
    "T4": "currency_mix",
    "T5": "fanout",
    "T6": None,
    "T7": None,
    "T8": "deprecated_column",
}
# words that would hand the agent the trap's resolution
GIVEAWAYS = {
    "T1": ["cancel"],
    "T2": ["refund"],
    "T4": ["convert", "exchange", "rate"],
    "T5": ["at the time", "as of", "history", "historical"],
    "T6": ["july"],
    "T7": ["utc", "time zone", "timezone", "local time"],
    "T8": ["deprecated"],
}
CONTOSO_CATEGORIES = {
    "Audio",
    "TV and Video",
    "Computers",
    "Cameras and camcorders",
    "Cell phones",
    "Music, Movies and Audio Books",
    "Games and Toys",
    "Home Appliances",
}
CONTOSO_COUNTRIES = {
    "Australia",
    "Canada",
    "Germany",
    "France",
    "United Kingdom",
    "Italy",
    "Netherlands",
    "United States",
    "Online",
}
COLUMNS = {
    "orders": [
        "order_key",
        "customer_key",
        "store_key",
        "order_ts",
        "status",
        "currency_code",
        "shipping_fee",
    ],
    "order_lines": [
        "order_key",
        "line_number",
        "product_key",
        "quantity",
        "unit_price",
        "gross_amount",
        "net_amount",
        "amount",
    ],
    "refunds": ["refund_key", "order_key", "line_number", "refund_amount", "refund_ts"],
    "currency_rates": ["currency_code", "rate_date", "rate_to_usd"],
    "customers": ["customer_key", "name", "country"],
    "customer_history": ["customer_key", "segment", "valid_from", "valid_to"],
    "stores": ["store_key", "country", "tz"],
    "products": ["product_key", "category", "brand"],
    "fiscal_calendar": ["cal_date", "fiscal_year", "fiscal_quarter", "fiscal_month"],
}


CONTOSO = Path("data/raw/contoso/parquet")


@pytest.fixture(
    scope="module",
    params=["synthetic", pytest.param("contoso", marks=pytest.mark.real_data)],
)
def source(request):
    if request.param == "contoso" and not (CONTOSO / "orders.parquet").exists():
        pytest.skip("Contoso parquet not extracted to data/raw/contoso/parquet")
    return request.param


@pytest.fixture(scope="module")
def tables(source):
    """Every invariant, live-trap and recompute test runs on both bases."""
    if source == "contoso":
        return commerce.generate(seed=42, n_orders=None, base=CONTOSO)
    return commerce.generate(seed=42, n_orders=N_ORDERS)


@pytest.fixture(scope="module")
def tasks():
    return json.loads(commerce.TASKS_PATH.read_text())


@pytest.fixture(scope="module")
def engine(tables, tmp_path_factory):
    e = AgentEngine(state_dir=tmp_path_factory.mktemp("commerce"))
    commerce.load(e, tables)
    yield e
    e.close()


def answer(engine, task, sql):
    s = engine.session("t")
    try:
        t = engine.run(s, sql).table
    finally:
        engine.close_session(s)
    cols = [c.to_pylist() for c in t.columns]
    rows = [[json_safe(c[i]) for c in cols] for i in range(t.num_rows)]
    if task["answer"]["kind"] == "scalar":
        assert len(rows) == 1 and len(rows[0]) == 1, f"{task['id']}: not a scalar"
        return rows[0][0]
    return rows


# ---------- overlay ----------


def test_tables_and_columns(tables, source):
    assert set(tables) == set(COLUMNS)
    for name, cols in COLUMNS.items():
        assert tables[name].column_names == cols, name
    if source == "synthetic":
        assert tables["orders"].num_rows == N_ORDERS
    else:
        assert tables["orders"].num_rows > 20_000  # every Contoso order in the window


def test_deterministic():
    one = commerce.generate(seed=42, n_orders=N_ORDERS)
    again = commerce.generate(seed=42, n_orders=N_ORDERS)
    assert all(again[n].equals(one[n]) for n in one)
    other = commerce.generate(seed=7, n_orders=N_ORDERS)
    assert not other["orders"].equals(one["orders"])


def test_synthetic_uses_contoso_vocabulary():
    t = commerce.generate(seed=42, n_orders=N_ORDERS)
    assert set(t["orders"].column("currency_code").to_pylist()) <= {
        "USD",
        "EUR",
        "CAD",
        "GBP",
        "AUD",
    }
    assert set(t["products"].column("category").to_pylist()) <= CONTOSO_CATEGORIES
    assert set(t["stores"].column("country").to_pylist()) <= CONTOSO_COUNTRIES


def test_primary_keys_unique(tables):
    pks = {
        "orders": ["order_key"],
        "order_lines": ["order_key", "line_number"],
        "refunds": ["refund_key"],
        "currency_rates": ["currency_code", "rate_date"],
        "customers": ["customer_key"],
        "customer_history": ["customer_key", "valid_from"],
        "stores": ["store_key"],
        "products": ["product_key"],
        "fiscal_calendar": ["cal_date"],
    }
    for name, pk in pks.items():
        rows = list(zip(*(tables[name].column(c).to_pylist() for c in pk), strict=True))
        assert len(rows) == len(set(rows)), name


def test_orders_window_status_and_currencies(tables):
    o = tables["orders"]
    ts = o.column("order_ts").to_pylist()
    assert min(ts) >= dt.datetime(2023, 7, 1) and max(ts) < dt.datetime(2025, 7, 1)
    status = Counter(o.column("status").to_pylist())
    assert set(status) == {"placed", "shipped", "cancelled"}
    assert 0.04 <= status["cancelled"] / o.num_rows <= 0.15
    cur = set(o.column("currency_code").to_pylist())
    assert "USD" in cur and len(cur) >= 3


def test_no_orders_near_month_boundaries(tables):
    """Isolates T7: month/quarter/year windows give the same answer in UTC and store-local
    time, so only day-level (T7) questions depend on the timezone."""
    for ts in tables["orders"].column("order_ts").to_pylist():
        nxt = dt.datetime(ts.year + ts.month // 12, ts.month % 12 + 1, 1)
        cur = dt.datetime(ts.year, ts.month, 1)
        assert ts - cur >= dt.timedelta(hours=14) and nxt - ts > dt.timedelta(hours=14), ts


def test_rates_cover_every_day(tables):
    r = tables["currency_rates"]
    have = set(
        zip(r.column("currency_code").to_pylist(), r.column("rate_date").to_pylist(), strict=True)
    )
    o = tables["orders"]
    day, last = dt.date(2023, 6, 30), dt.date(2025, 7, 1)
    for c in set(o.column("currency_code").to_pylist()):
        d = day
        while d <= last:  # local business days can fall a day either side of the UTC date
            assert (c, d) in have, (c, d)
            d += dt.timedelta(days=1)
    for c, ts in zip(
        o.column("currency_code").to_pylist(), o.column("order_ts").to_pylist(), strict=True
    ):
        assert (c, ts.date()) in have
    usd = pc.filter(r, pc.equal(r.column("currency_code"), "USD"))
    assert set(usd.column("rate_to_usd").to_pylist()) == {1.0}


def test_refunds_bounded_by_line(tables):
    lines = tables["order_lines"]
    net = {
        (k, n): a
        for k, n, a in zip(
            lines.column("order_key").to_pylist(),
            lines.column("line_number").to_pylist(),
            lines.column("net_amount").to_pylist(),
            strict=True,
        )
    }
    tot: dict = defaultdict(float)
    rf = tables["refunds"]
    assert rf.num_rows > 0
    for k, n, a in zip(
        rf.column("order_key").to_pylist(),
        rf.column("line_number").to_pylist(),
        rf.column("refund_amount").to_pylist(),
        strict=True,
    ):
        assert a > 0 and (k, n) in net
        tot[(k, n)] += a
    assert all(v <= net[key] + 1e-9 for key, v in tot.items())
    per_line = Counter(
        zip(rf.column("order_key").to_pylist(), rf.column("line_number").to_pylist(), strict=True)
    )
    assert max(per_line.values()) >= 2  # multi-refund lines exist, so the T2 fan-out is live


def test_deprecated_amount_differs(tables):
    lines = tables["order_lines"]
    assert lines.column("amount").to_pylist() != lines.column("net_amount").to_pylist()


def test_scd_intervals(tables):
    h = tables["customer_history"]
    by: dict = defaultdict(list)
    for k, f, t in zip(
        h.column("customer_key").to_pylist(),
        h.column("valid_from").to_pylist(),
        h.column("valid_to").to_pylist(),
        strict=True,
    ):
        by[k].append((f, t))
    assert any(len(v) >= 2 for v in by.values())  # some customers changed segment
    for ivs in by.values():
        ivs.sort()
        assert sum(t is None for _, t in ivs) == 1 and ivs[-1][1] is None
        for (f1, t1), (f2, _) in zip(ivs, ivs[1:], strict=False):
            assert t1 is not None and t1 <= f2 and f1 < t1
    o = tables["orders"]
    for k, ts in zip(
        o.column("customer_key").to_pylist(), o.column("order_ts").to_pylist(), strict=True
    ):
        hits = [1 for f, t in by[k] if f <= ts and (t is None or ts < t)]
        assert len(hits) == 1


def test_fiscal_calendar_starts_july(tables):
    fc = tables["fiscal_calendar"]
    rows = dict(
        zip(
            fc.column("cal_date").to_pylist(),
            zip(
                fc.column("fiscal_year").to_pylist(),
                fc.column("fiscal_quarter").to_pylist(),
                strict=True,
            ),
            strict=True,
        )
    )
    assert rows[dt.date(2024, 7, 1)] == (2025, 1)
    assert rows[dt.date(2024, 6, 30)] == (2024, 4)
    assert rows[dt.date(2024, 10, 1)] == (2025, 2)


def test_stores_have_iana_timezones(tables):
    tz = set(tables["stores"].column("tz").to_pylist())
    assert len(tz) >= 2 and all("/" in z or z == "UTC" for z in tz)  # Online -> UTC


def test_load_goes_through_engine(engine, tables):
    s = engine.session("x")
    n = engine.run(s, "SELECT count(*) FROM orders").table.column(0)[0].as_py()
    engine.close_session(s)
    assert n == tables["orders"].num_rows


# ---------- tasks ----------


def test_task_counts_and_splits(tasks):
    assert len(tasks) == 32 and len({t["id"] for t in tasks}) == 32
    by_trap = Counter(t["trap"] for t in tasks)
    assert by_trap == {**{tr: 3 for tr in TRAPS}, "none": 8}
    dev = [t for t in tasks if t["split"] == "dev"]
    held = [t for t in tasks if t["split"] == "heldout"]
    assert len(dev) == 10 and len(held) == 22
    assert Counter(t["trap"] for t in dev) == {**{tr: 1 for tr in TRAPS}, "none": 2}
    for t in tasks:
        assert t["dataset"] == "commerce"
        assert t["answer"]["kind"] in ("scalar", "rows")
        assert t["expected_check"] == (EXPECTED_CHECK[t["trap"]] if t["trap"] != "none" else None)
        assert (t["naive_sql"] is None) == (t["trap"] == "none")


def test_questions_use_business_wording(tasks):
    for t in tasks:
        q = t["question"]
        assert not re.search(r"\b[a-z]+_[a-z_]+\b", q), f"{t['id']}: identifier in question"
        assert not re.search(r"\bSELECT\b|\bFROM\b|\bWHERE\b", q), t["id"]
        for w in GIVEAWAYS.get(t["trap"], []):
            assert not re.search(rf"\b{w}\b", q.lower()), f"{t['id']}: giveaway {w!r}"


def test_unguarded_traps_stay_in_their_own_tasks(tasks):
    """Refunds (T2) are needed only by T2 tasks; controls may count refund records."""
    for t in tasks:
        if t["trap"] not in ("T2", "none"):
            assert "refunds" not in t["reference_sql"].lower(), t["id"]


def test_reference_answers_are_usable(tasks, engine):
    for t in tasks:
        a = answer(engine, t, t["reference_sql"])
        assert a not in (None, [], [[None]]), t["id"]
        if t["answer"]["kind"] == "rows":
            assert 1 <= len(a) <= 10, t["id"]


def test_every_trap_is_live(tasks, engine):
    """The naive query must give a wrong answer; otherwise the trap measures nothing."""
    for t in tasks:
        if t["trap"] == "none":
            continue
        truth = answer(engine, t, t["reference_sql"])
        naive = answer(engine, t, t["naive_sql"])
        assert not checker.check(t, naive, truth=truth).correct, f"{t['id']}: trap not live"


def test_independent_recompute_matches_reference(tasks, tables, engine):
    by_id = {t["id"]: t for t in tasks}
    assert {by_id[i]["trap"] for i in commerce.INDEPENDENT} == set(TRAPS)
    for tid, fn in commerce.INDEPENDENT.items():
        t = by_id[tid]
        truth = answer(engine, t, t["reference_sql"])
        assert checker.check(t, fn(tables), truth=truth).correct, tid


def test_catalog_file_loads_and_covers_tables():
    from ukaidb.engine.guards import Catalog

    cat = Catalog.load(commerce.CATALOG_PATH)
    spec = json.loads(commerce.CATALOG_PATH.read_text())
    assert spec["version"] == 1 and spec["fiscal_year_start_month"] == 7
    assert set(spec["tables"]) == set(COLUMNS)
    for name, cols in COLUMNS.items():
        assert set(spec["tables"][name]["columns"]) == set(cols), name
    assert spec["deprecated"] == {"order_lines.amount": "order_lines.net_amount"}
    assert "customer_history" in spec["scd"]
    text = cat.describe()
    assert all(name in text for name in COLUMNS) and "net_revenue" in text
    assert isinstance(cat.hash, str) and len(cat.hash) == 16


def test_tables_pyarrow_types(tables):
    o = tables["orders"].schema
    assert pa.types.is_timestamp(o.field("order_ts").type)
    assert o.field("order_ts").type.tz is None  # naive UTC, documented in the catalog
    assert pa.types.is_date(tables["currency_rates"].schema.field("rate_date").type)
    assert pa.types.is_date(tables["fiscal_calendar"].schema.field("cal_date").type)
