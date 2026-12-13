"""Phase 10 commerce warehouse: a base (synthetic or Contoso) plus the trap overlay, loader,
ground-truth preparation and independent recompute.

Tables: orders, order_lines, refunds, currency_rates, customers, customer_history, stores,
products, fiscal_calendar (contract: docs/DECISIONS.md "Phase 10 contracts"). Everything is
deterministic from (seed, n_orders, base) and uses only pyarrow and the standard library. Money is
stored in the order's local currency; the governed USD conversion uses the rate of the UTC date
of order_ts (for refunds too). Engine and bench code load it through `engine.load_table`.

Bases: `base=None` builds a synthetic base with Contoso's vocabulary; a path to the extracted
Contoso V2 parquet folder (untrusted data, read with pyarrow only) is mapped onto the same shapes.
The overlay (status, shipping_fee, amount, refunds, customer_history, fiscal_calendar) is shared.

    python -m ukaidb.bench.commerce --base data/raw/contoso/parquet --db data/commerce.duckdb
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import random
import tempfile
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.engine.api import AgentEngine

TASKS_PATH = Path(__file__).parent / "commerce_tasks.json"
CATALOG_PATH = Path(__file__).parent / "commerce_catalog.json"
TRUTH_PATH = Path(__file__).parent / "commerce_truth.json"

WINDOW_START = dt.datetime(2023, 7, 1)
WINDOW_END = dt.datetime(2025, 7, 1)  # exclusive
RATES_FIRST = dt.date(2023, 6, 30)
RATES_LAST = dt.date(2025, 7, 1)
FISCAL_FIRST = dt.date(2023, 1, 1)
FISCAL_LAST = dt.date(2025, 12, 31)

CURRENCIES = ["USD", "EUR", "CAD", "GBP", "AUD"]
BASE_RATES = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "AUD": 0.66, "CAD": 0.74}
# fixed country -> IANA zone map (one major zone each for multi-zone countries)
COUNTRY_TZ = {
    "Australia": "Australia/Sydney",
    "Canada": "America/Toronto",
    "France": "Europe/Paris",
    "Germany": "Europe/Berlin",
    "Italy": "Europe/Rome",
    "Netherlands": "Europe/Amsterdam",
    "United Kingdom": "Europe/London",
    "United States": "America/New_York",
    "Online": "UTC",
}
COUNTRY_CURRENCY = {
    "Australia": "AUD",
    "Canada": "CAD",
    "France": "EUR",
    "Germany": "EUR",
    "Italy": "EUR",
    "Netherlands": "EUR",
    "United Kingdom": "GBP",
    "United States": "USD",
}
# synthetic stores: (store_key, country, tz); Online is left to the real base (its UTC zone is
# the one tz without a region prefix)
STORES = [
    (1, "United States", "America/New_York"),
    (2, "United States", "America/Los_Angeles"),
    (3, "Canada", "America/Toronto"),
    (4, "United Kingdom", "Europe/London"),
    (5, "Germany", "Europe/Berlin"),
    (6, "France", "Europe/Paris"),
    (7, "Italy", "Europe/Rome"),
    (8, "Netherlands", "Europe/Amsterdam"),
    (9, "Australia", "Australia/Sydney"),
]
CATEGORIES = [
    "Audio",
    "TV and Video",
    "Computers",
    "Cameras and camcorders",
    "Cell phones",
    "Music, Movies and Audio Books",
    "Games and Toys",
    "Home Appliances",
]
BRANDS = [
    "Contoso",
    "Fabrikam",
    "Litware",
    "Adventure Works",
    "Wide World Importers",
    "Northwind Traders",
    "A. Datum",
    "Proseware",
    "The Phone Company",
    "Southridge Video",
    "Tailspin Toys",
]
SEGMENTS = ["Standard", "Silver", "Gold"]
COUNTRIES = ["AU", "CA", "DE", "FR", "GB", "IT", "NL", "US"]
_EDGE = dt.timedelta(hours=14)


def _stamp(rng: random.Random, d: dt.date) -> dt.datetime:
    """A time of day on date d that keeps order_ts >14h away from every UTC month boundary."""
    lo, hi = 0, 86400
    if d.day == 1:
        lo = 14 * 3600
    if (d + dt.timedelta(days=1)).day == 1:
        hi = 10 * 3600
    return dt.datetime(d.year, d.month, d.day) + dt.timedelta(seconds=rng.randrange(lo, hi))


def _history(
    rng: random.Random, customer_keys: list[int]
) -> list[tuple[int, str, dt.datetime, Any]]:
    rows = []
    first = dt.datetime(2023, 1, 1)
    span = 18 * 30 * 86400
    for k in customer_keys:
        n_seg = rng.choices([1, 2, 3], weights=[45, 40, 15])[0]
        cuts = sorted(
            dt.datetime(2023, 9, 1) + dt.timedelta(seconds=rng.randrange(span))
            for _ in range(n_seg - 1)
        )
        starts = [first, *cuts]
        seg = rng.choice(SEGMENTS)
        for i, f in enumerate(starts):
            to = starts[i + 1] if i + 1 < len(starts) else None
            rows.append((k, seg, f, to))
            seg = rng.choice([s for s in SEGMENTS if s != seg])
    return rows


def _split_cents(rng: random.Random, total: int, k: int) -> list[int]:
    cuts = sorted(rng.sample(range(1, total), k - 1)) if k > 1 else []
    edges = [0, *cuts, total]
    return [edges[i + 1] - edges[i] for i in range(k)]


class _Base:
    """What a base provides; the overlay adds everything else."""

    def __init__(self) -> None:
        self.orders: list[tuple[int, int, int, dt.datetime, str]] = []  # key, cust, store, ts, cur
        # key, line_number, product, qty, unit_price, gross, net (local currency)
        self.lines: list[tuple[int, int, int, int, float, float, float]] = []
        self.rates: dict[tuple[str, dt.date], float] = {}
        self.customers: pa.Table
        self.stores: pa.Table
        self.products: pa.Table


def _synthetic_rates(rng: random.Random) -> dict[tuple[str, dt.date], float]:
    out: dict[tuple[str, dt.date], float] = {}
    for cur in CURRENCIES:
        r = BASE_RATES[cur]
        d = RATES_FIRST
        while d <= RATES_LAST:
            if cur == "USD":
                out[(cur, d)] = 1.0
            else:
                out[(cur, d)] = round(r, 8)
                r *= 1 + rng.gauss(0, 0.003)
            d += dt.timedelta(days=1)
    return out


def _synthetic_base(rng: random.Random, n_orders: int) -> _Base:
    b = _Base()
    b.rates = _synthetic_rates(rng)
    n_customers = max(50, n_orders // 5)
    n_products = 60
    prod_price = [round(rng.uniform(10, 300), 2) for _ in range(n_products)]
    days = (WINDOW_END - WINDOW_START).days
    stamps: list[dt.datetime] = []
    while len(stamps) < n_orders:
        d = (WINDOW_START + dt.timedelta(days=rng.randrange(days))).date()
        if d.month not in (11, 12) and rng.random() > 0.7:
            continue  # holiday season is busier
        stamps.append(_stamp(rng, d))
    stamps.sort()
    for i, ts in enumerate(stamps, start=1):
        store = STORES[rng.randrange(len(STORES))]
        cur = COUNTRY_CURRENCY[store[1]]
        b.orders.append((i, rng.randint(1, n_customers), store[0], ts, cur))
        rate = b.rates[(cur, ts.date())]
        for ln in range(1, rng.choices([1, 2, 3, 4, 5], weights=[35, 30, 20, 10, 5])[0] + 1):
            pk = rng.randrange(n_products)
            qty = rng.randint(1, 4)
            unit = round(prod_price[pk] / rate, 2)
            gross = round(qty * unit, 2)
            net = round(gross * (1 - rng.choice([0.0, 0.0, 0.05, 0.1, 0.2])), 2)
            b.lines.append((i, ln, pk + 1, qty, unit, gross, net))
    b.customers = pa.table(
        {
            "customer_key": list(range(1, n_customers + 1)),
            "name": [f"Customer {k:05d}" for k in range(1, n_customers + 1)],
            "country": [rng.choice(COUNTRIES) for _ in range(n_customers)],
        },
        schema=_CUSTOMERS_SCHEMA,
    )
    b.stores = pa.table(
        {
            "store_key": [s[0] for s in STORES],
            "country": [s[1] for s in STORES],
            "tz": [s[2] for s in STORES],
        },
        schema=_STORES_SCHEMA,
    )
    b.products = pa.table(
        {
            "product_key": list(range(1, n_products + 1)),
            "category": [CATEGORIES[i % len(CATEGORIES)] for i in range(n_products)],
            "brand": [rng.choice(BRANDS) for _ in range(n_products)],
        },
        schema=_PRODUCTS_SCHEMA,
    )
    return b


def _contoso_base(rng: random.Random, base: Path, n_orders: int | None) -> _Base:
    def read(name: str) -> pa.Table:
        return pq.read_table(base / f"{name}.parquet")

    b = _Base()
    lo, hi = WINDOW_START.date(), WINDOW_END.date()
    orows = read("orders").select(["OrderKey", "CustomerKey", "StoreKey", "DT", "CurrencyCode"])
    sel = []
    for k, c, s, d, cur in zip(
        *(orows.column(n).to_pylist() for n in orows.column_names), strict=True
    ):
        if lo <= d.date() < hi and cur in CURRENCIES:
            sel.append((k, c, s, d.date(), cur))
    sel.sort()
    if n_orders is not None:
        sel = sel[:n_orders]
    keep = {s[0] for s in sel}

    fx = read("currencyexchange")
    fx_rows = zip(
        fx["Date"].to_pylist(),
        fx["FromCurrency"].to_pylist(),
        fx["ToCurrency"].to_pylist(),
        fx["Exchange"].to_pylist(),
        strict=True,
    )
    to_usd: dict[tuple[str, dt.date], float] = {}
    from_usd: dict[tuple[str, dt.date], float] = {}
    for d, f, t, e in fx_rows:
        day = d.date()
        if day < RATES_FIRST or day > RATES_LAST:
            continue
        if t == "USD" and f in CURRENCIES:
            to_usd[(f, day)] = float(e)
        if f == "USD" and t in CURRENCIES:
            from_usd[(t, day)] = float(e)
    d = RATES_FIRST
    while d <= RATES_LAST:
        for c in CURRENCIES:
            if (c, d) not in to_usd or (c, d) not in from_usd:
                raise ValueError(f"currencyexchange has no {c} rate on {d}")
        d += dt.timedelta(days=1)
    b.rates = to_usd

    ts_of: dict[int, dt.datetime] = {}
    cur_of: dict[int, str] = {}
    for k, c, s, day, cur in sel:
        ts = _stamp(rng, day)
        ts_of[k], cur_of[k] = ts, cur
        b.orders.append((k, c, s, ts, cur))

    rows = read("orderrows")
    cols = zip(
        rows["OrderKey"].to_pylist(),
        rows["RowNumber"].to_pylist(),
        rows["ProductKey"].to_pylist(),
        rows["Quantity"].to_pylist(),
        rows["UnitPrice"].to_pylist(),
        rows["NetPrice"].to_pylist(),
        strict=True,
    )
    for k, n, p, q, up, npx in cols:
        if k not in keep:
            continue
        r = from_usd[(cur_of[k], ts_of[k].date())]
        unit = float(up) * r
        b.lines.append((k, n, p, q, unit, q * unit, q * float(npx) * r))
    b.lines.sort(key=lambda x: (x[0], x[1]))

    cu = read("customer")
    b.customers = pa.table(
        {
            "customer_key": cu["CustomerKey"].to_pylist(),
            "name": [
                f"{g} {s}"
                for g, s in zip(cu["GivenName"].to_pylist(), cu["Surname"].to_pylist(), strict=True)
            ],
            "country": cu["Country"].to_pylist(),
        },
        schema=_CUSTOMERS_SCHEMA,
    )
    st = read("store")
    countries = st["CountryName"].to_pylist()
    b.stores = pa.table(
        {
            "store_key": st["StoreKey"].to_pylist(),
            "country": countries,
            "tz": [COUNTRY_TZ[c] for c in countries],
        },
        schema=_STORES_SCHEMA,
    )
    pr = read("product")
    b.products = pa.table(
        {
            "product_key": pr["ProductKey"].to_pylist(),
            "category": pr["CategoryName"].to_pylist(),
            "brand": pr["Brand"].to_pylist(),
        },
        schema=_PRODUCTS_SCHEMA,
    )
    return b


def generate(
    seed: int = 42,
    n_orders: int | None = 2000,
    base: str | Path | None = None,
) -> dict[str, pa.Table]:
    """Build the commerce warehouse. Synthetic when `base` is None (then `n_orders` is the exact
    orders row count); with a Contoso folder, `n_orders` keeps the first n orders in the window
    and None keeps all of them."""
    if base is None:
        if n_orders is None:
            raise ValueError("n_orders is required without a Contoso base")
        if n_orders < 1:
            raise ValueError("n_orders must be >= 1")
    rng = random.Random(seed)
    b = _synthetic_base(rng, n_orders) if base is None else _contoso_base(rng, Path(base), n_orders)  # type: ignore[arg-type]
    return _overlay(rng, b)


def _overlay(rng: random.Random, b: _Base) -> dict[str, pa.Table]:
    """Seeded trap overlay shared by every base."""
    lines_by_order: dict[int, list[tuple]] = defaultdict(list)
    for ln in b.lines:
        lines_by_order[ln[0]].append(ln)

    o_cols: dict[str, list] = {c: [] for c in COLUMNS_ORDERS}
    l_cols: dict[str, list] = {c: [] for c in COLUMNS_LINES}
    r_cols: dict[str, list] = {
        c: [] for c in ("refund_key", "order_key", "line_number", "refund_amount", "refund_ts")
    }
    refund_key = 0
    for key, cust, store, ts, cur in b.orders:
        status = rng.choices(["placed", "shipped", "cancelled"], weights=[22, 70, 8])[0]
        rate = b.rates[(cur, ts.date())]
        fee_usd = rng.choice([3.99, 5.99, 7.99, 9.99, 12.99])
        for col, val in zip(
            COLUMNS_ORDERS,
            (key, cust, store, ts, status, cur, round(fee_usd / rate, 2)),
            strict=True,
        ):
            o_cols[col].append(val)
        for _, ln, pk, qty, unit, gross, net in lines_by_order[key]:
            amount = round(net * (1 + rng.choice([0.05, 0.08, 0.1])), 2)
            for col, val in zip(
                COLUMNS_LINES, (key, ln, pk, qty, unit, gross, net, amount), strict=True
            ):
                l_cols[col].append(val)
            if status != "cancelled" and rng.random() < 0.10:
                k = rng.choices([1, 2, 3], weights=[55, 33, 12])[0]
                total_c = int(int(net * 100 + 1e-6) * rng.uniform(0.2, 1.0))
                if total_c >= k + 1:
                    for part in _split_cents(rng, total_c, k):
                        refund_key += 1
                        r_cols["refund_key"].append(refund_key)
                        r_cols["order_key"].append(key)
                        r_cols["line_number"].append(ln)
                        r_cols["refund_amount"].append(part / 100)
                        r_cols["refund_ts"].append(
                            ts + dt.timedelta(days=rng.randint(1, 30), seconds=rng.randrange(86400))
                        )

    cur_rows = sorted(b.rates)
    customer_keys = b.customers.column("customer_key").to_pylist()
    history = _history(rng, customer_keys)
    return {
        "orders": pa.table(o_cols, schema=_ORDERS_SCHEMA),
        "order_lines": pa.table(l_cols, schema=_LINES_SCHEMA),
        "refunds": pa.table(r_cols, schema=_REFUNDS_SCHEMA),
        "currency_rates": pa.table(
            {
                "currency_code": [c for c, _ in cur_rows],
                "rate_date": [d for _, d in cur_rows],
                "rate_to_usd": [b.rates[k] for k in cur_rows],
            },
            schema=_RATES_SCHEMA,
        ),
        "customers": b.customers,
        "customer_history": pa.table(
            {
                "customer_key": [h[0] for h in history],
                "segment": [h[1] for h in history],
                "valid_from": [h[2] for h in history],
                "valid_to": [h[3] for h in history],
            },
            schema=_HISTORY_SCHEMA,
        ),
        "stores": b.stores,
        "products": b.products,
        "fiscal_calendar": _fiscal_calendar(),
    }


COLUMNS_ORDERS = (
    "order_key",
    "customer_key",
    "store_key",
    "order_ts",
    "status",
    "currency_code",
    "shipping_fee",
)
COLUMNS_LINES = (
    "order_key",
    "line_number",
    "product_key",
    "quantity",
    "unit_price",
    "gross_amount",
    "net_amount",
    "amount",
)


def _fiscal_calendar() -> pa.Table:
    dates, fy, fq, fm = [], [], [], []
    d = FISCAL_FIRST
    while d <= FISCAL_LAST:
        month_in_fy = (d.month - 7) % 12 + 1
        dates.append(d)
        fy.append(d.year + 1 if d.month >= 7 else d.year)
        fm.append(month_in_fy)
        fq.append((month_in_fy - 1) // 3 + 1)
        d += dt.timedelta(days=1)
    return pa.table(
        {"cal_date": dates, "fiscal_year": fy, "fiscal_quarter": fq, "fiscal_month": fm},
        schema=_FISCAL_SCHEMA,
    )


_ORDERS_SCHEMA = pa.schema(
    [
        ("order_key", pa.int64()),
        ("customer_key", pa.int64()),
        ("store_key", pa.int64()),
        ("order_ts", pa.timestamp("us")),
        ("status", pa.string()),
        ("currency_code", pa.string()),
        ("shipping_fee", pa.float64()),
    ]
)
_LINES_SCHEMA = pa.schema(
    [
        ("order_key", pa.int64()),
        ("line_number", pa.int64()),
        ("product_key", pa.int64()),
        ("quantity", pa.int64()),
        ("unit_price", pa.float64()),
        ("gross_amount", pa.float64()),
        ("net_amount", pa.float64()),
        ("amount", pa.float64()),
    ]
)
_REFUNDS_SCHEMA = pa.schema(
    [
        ("refund_key", pa.int64()),
        ("order_key", pa.int64()),
        ("line_number", pa.int64()),
        ("refund_amount", pa.float64()),
        ("refund_ts", pa.timestamp("us")),
    ]
)
_RATES_SCHEMA = pa.schema(
    [("currency_code", pa.string()), ("rate_date", pa.date32()), ("rate_to_usd", pa.float64())]
)
_CUSTOMERS_SCHEMA = pa.schema(
    [("customer_key", pa.int64()), ("name", pa.string()), ("country", pa.string())]
)
_HISTORY_SCHEMA = pa.schema(
    [
        ("customer_key", pa.int64()),
        ("segment", pa.string()),
        ("valid_from", pa.timestamp("us")),
        ("valid_to", pa.timestamp("us")),
    ]
)
_STORES_SCHEMA = pa.schema(
    [("store_key", pa.int64()), ("country", pa.string()), ("tz", pa.string())]
)
_PRODUCTS_SCHEMA = pa.schema(
    [("product_key", pa.int64()), ("category", pa.string()), ("brand", pa.string())]
)
_FISCAL_SCHEMA = pa.schema(
    [
        ("cal_date", pa.date32()),
        ("fiscal_year", pa.int64()),
        ("fiscal_quarter", pa.int64()),
        ("fiscal_month", pa.int64()),
    ]
)


def load(engine: Any, tables: dict[str, pa.Table]) -> None:
    """Load every table through the engine (never the backend directly)."""
    for name, t in tables.items():
        engine.load_table(name, t)


# ---------- independent recompute (pure Python over the in-memory tables, no SQL) ----------


def _rows(t: pa.Table) -> list[dict[str, Any]]:
    cols = {c: t.column(c).to_pylist() for c in t.column_names}
    return [dict(zip(cols, vals, strict=True)) for vals in zip(*cols.values(), strict=True)]


_LINES_CACHE: list[Any] = []  # [(tables, _Lines)] of the last use


def _lines_of(tables: dict[str, pa.Table]) -> _Lines:
    if not _LINES_CACHE or _LINES_CACHE[0][0] is not tables:
        _LINES_CACHE[:] = [(tables, _Lines(tables))]
    return _LINES_CACHE[0][1]


class _Lines:
    """Order lines enriched with everything a governed revenue question needs."""

    def __init__(self, tables: dict[str, pa.Table]):
        rates = {
            (r["currency_code"], r["rate_date"]): r["rate_to_usd"]
            for r in _rows(tables["currency_rates"])
        }
        stores = {r["store_key"]: r for r in _rows(tables["stores"])}
        prods = {r["product_key"]: r for r in _rows(tables["products"])}
        fiscal = {r["cal_date"]: r for r in _rows(tables["fiscal_calendar"])}
        hist: dict[int, list[dict]] = defaultdict(list)
        for r in _rows(tables["customer_history"]):
            hist[r["customer_key"]].append(r)
        refunded: dict[tuple[int, int], float] = defaultdict(float)
        for r in _rows(tables["refunds"]):
            refunded[(r["order_key"], r["line_number"])] += r["refund_amount"]
        orders = {r["order_key"]: r for r in _rows(tables["orders"])}
        self.orders = orders
        self.rows: list[dict[str, Any]] = []
        for ln in _rows(tables["order_lines"]):
            o = orders[ln["order_key"]]
            ts = o["order_ts"]
            rate = rates[(o["currency_code"], ts.date())]
            tz = ZoneInfo(stores[o["store_key"]]["tz"])
            local = ts.replace(tzinfo=dt.UTC).astimezone(tz).date()
            seg = next(
                h["segment"]
                for h in hist[o["customer_key"]]
                if h["valid_from"] <= ts and (h["valid_to"] is None or ts < h["valid_to"])
            )
            cur_seg = next(h["segment"] for h in hist[o["customer_key"]] if h["valid_to"] is None)
            self.rows.append(
                {
                    **ln,
                    "status": o["status"],
                    "rate": rate,
                    "ts": ts,
                    "local_date": local,
                    "segment": seg,
                    "current_segment": cur_seg,
                    "store_country": stores[o["store_key"]]["country"],
                    "category": prods[ln["product_key"]]["category"],
                    "brand": prods[ln["product_key"]]["brand"],
                    "fiscal": fiscal[local],
                    "refunded": refunded.get((ln["order_key"], ln["line_number"]), 0.0),
                }
            )
        self.rates = rates
        self.stores = stores
        self.prods = prods

    def live(self) -> list[dict[str, Any]]:
        return [r for r in self.rows if r["status"] != "cancelled"]


def _net_revenue(r: dict[str, Any]) -> float:
    return (r["net_amount"] - r["refunded"]) * r["rate"]


def _net_sales(r: dict[str, Any]) -> float:
    return r["net_amount"] * r["rate"]


def _ind_t1(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds), calendar 2024 (store-local dates)."""
    return sum(_net_sales(r) for r in _lines_of(tables).live() if r["local_date"].year == 2024)


def _ind_t2(tables: dict[str, pa.Table]) -> Any:
    """Net revenue in USD by month number, Jan-Jun 2025 (store-local dates)."""
    out: dict[int, float] = defaultdict(float)
    for r in _lines_of(tables).live():
        d = r["local_date"]
        if d.year == 2025 and d.month <= 6:
            out[d.month] += _net_revenue(r)
    return [[m, v] for m, v in sorted(out.items())]


T3_CATEGORY = "Computers"  # category literal of task C-T3-1


def _ind_t3(tables: dict[str, pa.Table]) -> Any:
    """Shipping fees in USD, 2024, on orders that include a Computers item."""
    lines = _lines_of(tables)
    keys = {r["order_key"] for r in lines.rows if r["category"] == T3_CATEGORY}
    total = 0.0
    for k in keys:
        o = lines.orders[k]
        if o["status"] == "cancelled":
            continue
        tz = ZoneInfo(lines.stores[o["store_key"]]["tz"])
        d = o["order_ts"].replace(tzinfo=dt.UTC).astimezone(tz).date()
        if d.year == 2024:
            total += o["shipping_fee"] * lines.rates[(o["currency_code"], o["order_ts"].date())]
    return total


def _ind_t4(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds), second half of 2024 (store-local dates)."""
    return sum(
        _net_sales(r)
        for r in _lines_of(tables).live()
        if dt.date(2024, 7, 1) <= r["local_date"] <= dt.date(2024, 12, 31)
    )


def _ind_t5(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds) by the customer's segment at order time, calendar 2024."""
    out: dict[str, float] = defaultdict(float)
    for r in _lines_of(tables).live():
        if r["local_date"].year == 2024:
            out[r["segment"]] += _net_sales(r)
    return [[s, v] for s, v in sorted(out.items())]


def _ind_t6(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds), fiscal 2025 quarter 2."""
    return sum(
        _net_sales(r)
        for r in _lines_of(tables).live()
        if r["fiscal"]["fiscal_year"] == 2025 and r["fiscal"]["fiscal_quarter"] == 2
    )


def _ind_t7(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds) on the store-local day 2024-11-29."""
    return sum(
        _net_sales(r) for r in _lines_of(tables).live() if r["local_date"] == dt.date(2024, 11, 29)
    )


def _ind_t8(tables: dict[str, pa.Table]) -> Any:
    """Net sales (net_amount before refunds) in USD, calendar 2024."""
    return sum(
        r["net_amount"] * r["rate"]
        for r in _lines_of(tables).live()
        if r["local_date"].year == 2024
    )


# one task per trap (the first of each trap's three; ids in commerce_tasks.json)
INDEPENDENT: dict[str, Callable[[dict[str, pa.Table]], Any]] = {
    "C-T1-1": _ind_t1,
    "C-T2-1": _ind_t2,
    "C-T3-1": _ind_t3,
    "C-T4-1": _ind_t4,
    "C-T5-1": _ind_t5,
    "C-T6-1": _ind_t6,
    "C-T7-1": _ind_t7,
    "C-T8-1": _ind_t8,
}


# ---------- prepare: load the warehouse into a DuckDB file and record ground truth ----------


def data_hash(base: str | Path | None, seed: int, n_orders: int | None = None) -> str:
    """sha256 over the base parquet files' bytes (sorted by name) plus the seed; for the
    synthetic base, over the generator parameters."""
    h = hashlib.sha256()
    if base is None:
        h.update(f"synthetic:n_orders={n_orders}".encode())
    else:
        for f in sorted(Path(base).glob("*.parquet")):
            h.update(f.name.encode())
            with f.open("rb") as fh:
                while chunk := fh.read(1 << 20):
                    h.update(chunk)
    h.update(f"seed={seed}".encode())
    return h.hexdigest()


def _json_rows(table: pa.Table) -> list[list[Any]]:
    from ukaidb.bench.datasets import json_safe

    cols = [c.to_pylist() for c in table.columns]
    return [[json_safe(c[i]) for c in cols] for i in range(table.num_rows)]


def prepare(
    db_path: str | Path,
    base: str | Path | None = None,
    seed: int = 42,
    n_orders: int | None = None,
    truth_path: str | Path = TRUTH_PATH,
) -> dict[str, Any]:
    """Generate the warehouse, load it into db_path through the engine, run every task's
    reference_sql and write the answers to truth_path. Returns the truth document."""
    tables = generate(seed=seed, n_orders=n_orders, base=base)
    tasks = json.loads(TASKS_PATH.read_text())
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    answers: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as state:
        engine = AgentEngine(DuckDBBackend(str(db_path)), state_dir=state, rebuild=False)
        try:
            load(engine, tables)
            sess = engine.session("commerce-truth")
            for t in tasks:
                rows = _json_rows(engine.run(sess, t["reference_sql"]).table)
                answers[t["id"]] = rows[0][0] if t["answer"]["kind"] == "scalar" else rows
        finally:
            engine.close()
    doc = {"data_hash": data_hash(base, seed, n_orders), "seed": seed, "answers": answers}
    Path(truth_path).write_text(json.dumps(doc, indent=1) + "\n")
    return doc


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Build the commerce warehouse and its ground truth.")
    ap.add_argument(
        "--base", default=None, help="extracted Contoso parquet folder (omit: synthetic)"
    )
    ap.add_argument("--db", default="data/commerce.duckdb")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--n-orders", type=int, default=None)
    ap.add_argument("--truth", default=str(TRUTH_PATH))
    a = ap.parse_args(argv)
    doc = prepare(a.db, a.base, a.seed, a.n_orders, a.truth)
    print(
        f"wrote {a.db} and {a.truth} ({len(doc['answers'])} answers, hash {doc['data_hash'][:12]})"
    )


if __name__ == "__main__":
    main()
