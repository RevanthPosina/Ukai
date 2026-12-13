"""Phase 10 lean-docs addendum: docs_mode="lean" and the lean commerce catalog.
Contracts: docs/DECISIONS.md "Docs mode"; plan: docs/phase10_plan.md addendum."""

from __future__ import annotations

import json
import re

from ukaidb.bench import commerce
from ukaidb.engine.guards import Catalog, check_sql

LEAN_PATH = commerce.CATALOG_PATH.parent / "commerce_catalog_lean.json"
MACHINE_KEYS = ("scd", "required_filters", "money", "deprecated")
PITFALL_PHRASES = [  # prose only: column names such as valid_from must still print
    "never",
    "do not",
    "don't",
    "deprecated",
    "legacy",
    "first",
    "per line",
    "once per",
    "after joining",
    "fan",
    "duplicate",
    "unless",
    "always",
    "join",
    "<>",
]


def _spec(path):
    return json.loads(path.read_text())


def test_lean_machine_rules_identical_to_full():
    full, lean = _spec(commerce.CATALOG_PATH), _spec(LEAN_PATH)
    assert lean["docs_mode"] == "lean" and full.get("docs_mode", "full") == "full"
    for k in MACHINE_KEYS:
        assert lean[k] == full[k], k
    assert lean["reporting_timezone"] == full["reporting_timezone"]
    assert lean["fiscal_year_start_month"] == full["fiscal_year_start_month"]
    assert set(lean["tables"]) == set(full["tables"])
    for name, t in full["tables"].items():
        lt = lean["tables"][name]
        assert lt["primary_key"] == t["primary_key"] and lt["grain"] == t["grain"], name
        assert set(lt["columns"]) == set(t["columns"]), name


def test_lean_describe_has_no_sql_coaching():
    text = Catalog.load(LEAN_PATH).describe()
    for heading in ("Required filters", "History (slowly changing)", "Money:", "Deprecated"):
        assert heading not in text, heading
    low = text.lower()
    for phrase in PITFALL_PHRASES:
        assert phrase not in low, phrase
    spec = _spec(LEAN_PATH)
    for name, t in spec["tables"].items():
        assert name in text
        for col in t["columns"]:
            assert re.search(rf"- {re.escape(col)}:", text), (name, col)
        assert "Primary key: " + ", ".join(t["primary_key"]) in text
    for d in ("net_revenue", "net_sales", "gross_sales", "shipping_revenue", "business_day"):
        assert d in text


def test_full_describe_unchanged_by_default():
    text = Catalog.load(commerce.CATALOG_PATH).describe()
    assert "Required filters" in text and "Deprecated columns" in text and "Money:" in text


def test_docs_mode_changes_hash_not_checks():
    full = Catalog.load(commerce.CATALOG_PATH)
    lean = Catalog.load(LEAN_PATH)
    assert full.hash != lean.hash
    spec = _spec(commerce.CATALOG_PATH)
    spec["docs_mode"] = "lean"
    assert Catalog.from_dict(spec).hash != full.hash
    for t in json.loads(commerce.TASKS_PATH.read_text()):
        for sql in (t["reference_sql"], t["naive_sql"]):
            if sql:
                assert check_sql(sql, full) == check_sql(sql, lean), t["id"]


def test_lean_descriptions_match_the_data():
    spec = _spec(LEAN_PATH)
    tables = commerce.generate(seed=42, n_orders=500)
    cur = set(tables["orders"].column("currency_code").to_pylist())
    desc = spec["tables"]["orders"]["columns"]["currency_code"]
    assert {c for c in ("USD", "EUR", "GBP", "CAD", "AUD", "JPY") if c in desc} >= cur
    assert "JPY" not in desc
    assert "two-letter" not in spec["tables"]["stores"]["columns"]["country"]
