"""Phase 10 acceptance: Contoso base mapping fidelity and prepare/truth.
Contoso tests are real_data (skipped unless data/raw/contoso/parquet exists).
Contracts: docs/DECISIONS.md "Contoso base mapping" and "Prepare and truth"."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from ukaidb.bench import checker, commerce

CONTOSO = Path("data/raw/contoso/parquet")
LO, HI = dt.datetime(2023, 7, 1), dt.datetime(2025, 7, 1)

needs_contoso = pytest.mark.skipif(
    not (CONTOSO / "orders.parquet").exists(), reason="Contoso parquet not extracted"
)


def _naive(ts):
    return ts.replace(tzinfo=None) if ts is not None else None


@pytest.fixture(scope="module")
def raw():
    return {f.stem: pq.read_table(f) for f in CONTOSO.glob("*.parquet")}


@pytest.fixture(scope="module")
def mapped():
    return commerce.generate(seed=42, n_orders=None, base=CONTOSO)


@pytest.mark.real_data
@needs_contoso
def test_orders_keep_real_dates_and_window(raw, mapped):
    src = {
        k: _naive(d)
        for k, d in zip(
            raw["orders"]["OrderKey"].to_pylist(), raw["orders"]["DT"].to_pylist(), strict=True
        )
    }
    in_window = {k for k, d in src.items() if LO <= d < HI}
    o = mapped["orders"]
    keys = o.column("order_key").to_pylist()
    assert set(keys) == in_window  # n_orders=None keeps every order in the window
    for k, ts in zip(keys, o.column("order_ts").to_pylist(), strict=True):
        assert ts.date() == src[k].date(), k  # real date, synthesized time of day
    assert len({ts.time() for ts in o.column("order_ts").to_pylist()}) > 100


@pytest.mark.real_data
@needs_contoso
def test_line_amounts_use_real_prices_and_rates(raw, mapped):
    fx = {}
    for d, f, t, e in zip(
        raw["currencyexchange"]["Date"].to_pylist(),
        raw["currencyexchange"]["FromCurrency"].to_pylist(),
        raw["currencyexchange"]["ToCurrency"].to_pylist(),
        raw["currencyexchange"]["Exchange"].to_pylist(),
        strict=True,
    ):
        fx[(f, t, d.date())] = float(e)
    o = mapped["orders"]
    order = {
        k: (c, ts.date())
        for k, c, ts in zip(
            o.column("order_key").to_pylist(),
            o.column("currency_code").to_pylist(),
            o.column("order_ts").to_pylist(),
            strict=True,
        )
    }
    rows = raw["orderrows"]
    src = {
        (k, n): (q, float(up), float(npx))
        for k, n, q, up, npx in zip(
            rows["OrderKey"].to_pylist(),
            rows["RowNumber"].to_pylist(),
            rows["Quantity"].to_pylist(),
            rows["UnitPrice"].to_pylist(),
            rows["NetPrice"].to_pylist(),
            strict=True,
        )
    }
    lines = mapped["order_lines"]
    checked = 0
    for k, n, q, gross, net in zip(
        lines.column("order_key").to_pylist(),
        lines.column("line_number").to_pylist(),
        lines.column("quantity").to_pylist(),
        lines.column("gross_amount").to_pylist(),
        lines.column("net_amount").to_pylist(),
        strict=True,
    ):
        sq, up, npx = src[(k, n)]
        cur, day = order[k]
        r = fx[("USD", cur, day)]
        assert q == sq
        assert gross == pytest.approx(sq * up * r, rel=1e-6)
        assert net == pytest.approx(sq * npx * r, rel=1e-6)
        checked += 1
    assert checked > 50_000

    rates = mapped["currency_rates"]
    for c, d, rate in zip(
        rates.column("currency_code").to_pylist(),
        rates.column("rate_date").to_pylist(),
        rates.column("rate_to_usd").to_pylist(),
        strict=True,
    ):
        assert rate == pytest.approx(fx[(c, "USD", d)], rel=1e-9)


@pytest.mark.real_data
@needs_contoso
def test_dimensions_come_from_contoso(raw, mapped):
    cat = dict(
        zip(
            raw["product"]["ProductKey"].to_pylist(),
            raw["product"]["CategoryName"].to_pylist(),
            strict=True,
        )
    )
    p = mapped["products"]
    for k, c in zip(
        p.column("product_key").to_pylist(), p.column("category").to_pylist(), strict=True
    ):
        assert cat[k] == c
    st = mapped["stores"]
    assert "Online" in st.column("country").to_pylist()
    tz = dict(zip(st.column("country").to_pylist(), st.column("tz").to_pylist(), strict=True))
    assert tz["Online"] == "UTC" and tz["United States"].startswith("America/")
    names = set(mapped["customers"].column("name").to_pylist())
    g, s = raw["customer"]["GivenName"].to_pylist()[0], raw["customer"]["Surname"].to_pylist()[0]
    assert f"{g} {s}" in names


@pytest.mark.real_data
@needs_contoso
def test_n_orders_with_base_takes_first_keys_in_window(mapped):
    small = commerce.generate(seed=42, n_orders=500, base=CONTOSO)
    keys = sorted(mapped["orders"].column("order_key").to_pylist())[:500]
    assert sorted(small["orders"].column("order_key").to_pylist()) == keys


def test_prepare_writes_truth_and_db(tmp_path):
    truth_path = tmp_path / "truth.json"
    db = tmp_path / "commerce.duckdb"
    commerce.prepare(str(db), base=None, seed=42, n_orders=3000, truth_path=truth_path)
    assert db.exists()
    spec = json.loads(truth_path.read_text())
    tasks = json.loads(commerce.TASKS_PATH.read_text())
    assert spec["seed"] == 42 and isinstance(spec["data_hash"], str)
    assert set(spec["answers"]) == {t["id"] for t in tasks}
    assert all(v is not None for v in spec["answers"].values())
    json.dumps(spec["answers"])  # JSON-safe (dates ISO, Decimal -> float)


def test_checker_merges_committed_commerce_truth():
    if not commerce.TRUTH_PATH.exists():
        pytest.skip("commerce_truth.json not generated yet")
    spec = json.loads(commerce.TRUTH_PATH.read_text())
    tid = sorted(spec["answers"])[0]
    assert checker.truth_for(tid) == spec["answers"][tid]
    assert checker.truth_for("T01") is not None  # taxi truth still there


@pytest.mark.real_data
@needs_contoso
def test_committed_truth_matches_current_contoso_files():
    spec = json.loads(commerce.TRUTH_PATH.read_text())
    assert spec["data_hash"] == commerce.data_hash(CONTOSO, seed=spec["seed"])


@pytest.mark.real_data
@needs_contoso
def test_mapped_tables_have_no_decimals(mapped):
    """Contoso money columns are decimal128; the mapping converts them to float64."""
    for name, tbl in mapped.items():
        for f in tbl.schema:
            assert "decimal" not in str(f.type), (name, f.name)
