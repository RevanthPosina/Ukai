"""Phase 10 commerce warehouse: synthetic base plus the trap overlay, loader, independent recompute.

Tables: orders, order_lines, refunds, currency_rates, customers, customer_history, stores,
products, fiscal_calendar (contract: docs/DECISIONS.md "Phase 10 contracts"). Everything is
deterministic from (seed, n_orders) and uses only pyarrow and the standard library. Money is
stored in the order's local currency; the governed USD conversion uses the rate of the UTC date
of order_ts (for refunds too). Engine and bench code load it through `engine.load_table`.
"""

from __future__ import annotations

import datetime as dt
import random
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pyarrow as pa

TASKS_PATH = Path(__file__).parent / "commerce_tasks.json"
CATALOG_PATH = Path(__file__).parent / "commerce_catalog.json"

WINDOW_START = dt.datetime(2023, 7, 1)
WINDOW_END = dt.datetime(2025, 7, 1)  # exclusive
RATES_FIRST = dt.date(2023, 6, 30)
RATES_LAST = dt.date(2025, 7, 1)
FISCAL_FIRST = dt.date(2023, 1, 1)
FISCAL_LAST = dt.date(2025, 12, 31)

# (store_key, country, tz, currency)
STORES = [
    (1, "US", "America/New_York", "USD"),
    (2, "US", "America/Los_Angeles", "USD"),
    (3, "GB", "Europe/London", "GBP"),
    (4, "DE", "Europe/Berlin", "EUR"),
    (5, "FR", "Europe/Paris", "EUR"),
    (6, "JP", "Asia/Tokyo", "JPY"),
    (7, "AU", "Australia/Sydney", "AUD"),
    (8, "CA", "America/Toronto", "CAD"),
]
BASE_RATES = {"USD": 1.0, "EUR": 1.08, "GBP": 1.27, "JPY": 0.0067, "AUD": 0.66, "CAD": 0.74}
CATEGORIES = ["Electronics", "Apparel", "Home", "Toys", "Sports", "Beauty"]
BRANDS = [
    "Acme",
    "Borealis",
    "Cobalt",
    "Dynamo",
    "Everly",
    "Fjord",
    "Gale",
    "Helix",
    "Ivory",
    "Juniper",
]
SEGMENTS = ["Standard", "Silver", "Gold"]
COUNTRIES = ["US", "GB", "DE", "FR", "JP", "AU", "CA"]


def _rates(rng: random.Random) -> dict[tuple[str, dt.date], float]:
    out: dict[tuple[str, dt.date], float] = {}
    for cur, base in BASE_RATES.items():
        r = base
        d = RATES_FIRST
        while d <= RATES_LAST:
            if cur == "USD":
                out[(cur, d)] = 1.0
            else:
                out[(cur, d)] = round(r, 8)
                r *= 1 + rng.gauss(0, 0.003)
            d += dt.timedelta(days=1)
    return out


def _order_times(rng: random.Random, n: int) -> list[dt.datetime]:
    days = (WINDOW_END - WINDOW_START).days
    out: list[dt.datetime] = []
    while len(out) < n:
        d = WINDOW_START + dt.timedelta(days=rng.randrange(days))
        if d.month not in (11, 12) and rng.random() > 0.7:
            continue  # holiday season is busier
        ts = d + dt.timedelta(seconds=rng.randrange(86400))
        nxt = dt.datetime(ts.year + ts.month // 12, ts.month % 12 + 1, 1)
        edge = dt.timedelta(hours=14)
        if ts - dt.datetime(ts.year, ts.month, 1) < edge or nxt - ts <= edge:
            continue  # keep month windows identical in UTC and store-local time (isolates T7)
        out.append(ts)
    out.sort()
    return out


def _history(rng: random.Random, n_customers: int) -> list[tuple[int, str, dt.datetime, Any]]:
    rows = []
    first = dt.datetime(2023, 1, 1)
    for k in range(1, n_customers + 1):
        n_seg = rng.choices([1, 2, 3], weights=[45, 40, 15])[0]
        cuts = sorted(
            dt.datetime(2023, 9, 1) + dt.timedelta(seconds=rng.randrange(18 * 30 * 86400))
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


def generate(
    seed: int = 42,
    n_orders: int | None = 2000,
    base: str | Path | None = None,
) -> dict[str, pa.Table]:
    """Build the commerce warehouse. `n_orders` is the exact orders row count."""
    if base is not None:
        raise NotImplementedError("Contoso base mapping not implemented yet")
    if n_orders is None:
        raise ValueError("n_orders is required without a Contoso base")
    if n_orders < 1:
        raise ValueError("n_orders must be >= 1")
    rng = random.Random(seed)

    rates = _rates(rng)
    n_customers = max(50, n_orders // 5)
    history = _history(rng, n_customers)
    n_products = 60
    prod_price = [round(rng.uniform(10, 300), 2) for _ in range(n_products)]
    times = _order_times(rng, n_orders)

    o_cols: dict[str, list] = {
        c: []
        for c in (
            "order_key",
            "customer_key",
            "store_key",
            "order_ts",
            "status",
            "currency_code",
            "shipping_fee",
        )
    }
    l_cols: dict[str, list] = {
        c: []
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
    }
    r_cols: dict[str, list] = {
        c: [] for c in ("refund_key", "order_key", "line_number", "refund_amount", "refund_ts")
    }
    refund_key = 0
    for i, ts in enumerate(times, start=1):
        store = STORES[rng.randrange(len(STORES))]
        cur = store[3]
        status = rng.choices(["placed", "shipped", "cancelled"], weights=[22, 70, 8])[0]
        rate = rates[(cur, ts.date())]
        fee_usd = rng.choice([3.99, 5.99, 7.99, 9.99, 12.99])
        o_cols["order_key"].append(i)
        o_cols["customer_key"].append(rng.randint(1, n_customers))
        o_cols["store_key"].append(store[0])
        o_cols["order_ts"].append(ts)
        o_cols["status"].append(status)
        o_cols["currency_code"].append(cur)
        o_cols["shipping_fee"].append(round(fee_usd / rate, 2))
        for ln in range(1, rng.choices([1, 2, 3, 4, 5], weights=[35, 30, 20, 10, 5])[0] + 1):
            pk = rng.randrange(n_products)
            qty = rng.randint(1, 4)
            unit = round(prod_price[pk] / rate, 2)
            gross = round(qty * unit, 2)
            net = round(gross * (1 - rng.choice([0.0, 0.0, 0.05, 0.1, 0.2])), 2)
            amount = round(net * (1 + rng.choice([0.05, 0.08, 0.1])), 2)
            l_cols["order_key"].append(i)
            l_cols["line_number"].append(ln)
            l_cols["product_key"].append(pk + 1)
            l_cols["quantity"].append(qty)
            l_cols["unit_price"].append(unit)
            l_cols["gross_amount"].append(gross)
            l_cols["net_amount"].append(net)
            l_cols["amount"].append(amount)
            if status != "cancelled" and rng.random() < 0.10:
                k = rng.choices([1, 2, 3], weights=[55, 33, 12])[0]
                net_c = round(net * 100)
                total_c = int(net_c * rng.uniform(0.2, 1.0))
                if total_c >= k + 1:
                    for part in _split_cents(rng, total_c, k):
                        refund_key += 1
                        r_cols["refund_key"].append(refund_key)
                        r_cols["order_key"].append(i)
                        r_cols["line_number"].append(ln)
                        r_cols["refund_amount"].append(part / 100)
                        r_cols["refund_ts"].append(
                            ts + dt.timedelta(days=rng.randint(1, 30), seconds=rng.randrange(86400))
                        )

    orders = pa.table(o_cols, schema=_ORDERS_SCHEMA)
    lines = pa.table(l_cols, schema=_LINES_SCHEMA)
    refunds = pa.table(r_cols, schema=_REFUNDS_SCHEMA)

    cur_rows = sorted(rates)
    currency_rates = pa.table(
        {
            "currency_code": [c for c, _ in cur_rows],
            "rate_date": [d for _, d in cur_rows],
            "rate_to_usd": [rates[k] for k in cur_rows],
        },
        schema=_RATES_SCHEMA,
    )
    customers = pa.table(
        {
            "customer_key": list(range(1, n_customers + 1)),
            "name": [f"Customer {k:05d}" for k in range(1, n_customers + 1)],
            "country": [rng.choice(COUNTRIES) for _ in range(n_customers)],
        },
        schema=_CUSTOMERS_SCHEMA,
    )
    customer_history = pa.table(
        {
            "customer_key": [h[0] for h in history],
            "segment": [h[1] for h in history],
            "valid_from": [h[2] for h in history],
            "valid_to": [h[3] for h in history],
        },
        schema=_HISTORY_SCHEMA,
    )
    stores = pa.table(
        {
            "store_key": [s[0] for s in STORES],
            "country": [s[1] for s in STORES],
            "tz": [s[2] for s in STORES],
        },
        schema=_STORES_SCHEMA,
    )
    products = pa.table(
        {
            "product_key": list(range(1, n_products + 1)),
            "category": [CATEGORIES[i % len(CATEGORIES)] for i in range(n_products)],
            "brand": [rng.choice(BRANDS) for _ in range(n_products)],
        },
        schema=_PRODUCTS_SCHEMA,
    )
    return {
        "orders": orders,
        "order_lines": lines,
        "refunds": refunds,
        "currency_rates": currency_rates,
        "customers": customers,
        "customer_history": customer_history,
        "stores": stores,
        "products": products,
        "fiscal_calendar": _fiscal_calendar(),
    }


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
    return sum(_net_sales(r) for r in _Lines(tables).live() if r["local_date"].year == 2024)


def _ind_t2(tables: dict[str, pa.Table]) -> Any:
    """Net revenue in USD by month number, Jan-Jun 2025 (store-local dates)."""
    out: dict[int, float] = defaultdict(float)
    for r in _Lines(tables).live():
        d = r["local_date"]
        if d.year == 2025 and d.month <= 6:
            out[d.month] += _net_revenue(r)
    return [[m, v] for m, v in sorted(out.items())]


def _ind_t3(tables: dict[str, pa.Table]) -> Any:
    """Shipping fees in USD, 2024, on orders that include an Electronics item."""
    lines = _Lines(tables)
    keys = {r["order_key"] for r in lines.rows if r["category"] == "Electronics"}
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
        for r in _Lines(tables).live()
        if dt.date(2024, 7, 1) <= r["local_date"] <= dt.date(2024, 12, 31)
    )


def _ind_t5(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds) by the customer's segment at order time, calendar 2024."""
    out: dict[str, float] = defaultdict(float)
    for r in _Lines(tables).live():
        if r["local_date"].year == 2024:
            out[r["segment"]] += _net_sales(r)
    return [[s, v] for s, v in sorted(out.items())]


def _ind_t6(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds), fiscal 2025 quarter 2."""
    return sum(
        _net_sales(r)
        for r in _Lines(tables).live()
        if r["fiscal"]["fiscal_year"] == 2025 and r["fiscal"]["fiscal_quarter"] == 2
    )


def _ind_t7(tables: dict[str, pa.Table]) -> Any:
    """Net sales in USD (before refunds) on the store-local day 2024-11-29."""
    return sum(
        _net_sales(r) for r in _Lines(tables).live() if r["local_date"] == dt.date(2024, 11, 29)
    )


def _ind_t8(tables: dict[str, pa.Table]) -> Any:
    """Net sales (net_amount before refunds) in USD, calendar 2024."""
    return sum(
        r["net_amount"] * r["rate"] for r in _Lines(tables).live() if r["local_date"].year == 2024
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
