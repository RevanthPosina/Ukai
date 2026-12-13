"""`ukai demo-commerce`: the semantic layer in five acts, with no LLM calls.

  1. the trap         C-T5-1: the naive SQL and the reference SQL give different numbers
  2. governed metric  the same question through query_metrics equals the reference
  3. refusal          a metric/dimension pair that would fan out is refused, with a hint
  4. line filter      shipping revenue on orders with at least one Computers item
  5. audit            explain_answer for act 2's query

Without --db it builds a synthetic commerce database in a temporary directory (SIMULATED data).
A --db you give is never written: the demo works on a temporary copy of the file, and the
engine's state goes to a temporary directory too. Every number printed comes from engine
results.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from ukaidb import _name
from ukaidb.agents.tools import ToolBox
from ukaidb.bench import commerce
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.guards import Catalog
from ukaidb.engine.semantic import SemanticModel
from ukaidb.server.demo import Out

TASK_ID = "C-T5-1"
SYNTHETIC_ORDERS = 3000
_DIR = commerce.CATALOG_PATH.parent
CATALOG_LEAN = _DIR / "commerce_catalog_lean.json"
SEMANTIC = _DIR / "commerce_semantic.json"
REQUEST = {
    "metrics": ["net_sales"],
    "group_by": ["customer_segment"],
    "filters": [{"dimension": "business_year", "op": "=", "value": 2024}],
}
REFUSED = {"metrics": ["shipping_revenue"], "group_by": ["product_category"]}
LINE_FILTER = {
    "metrics": ["shipping_revenue"],
    "filters": [
        {"dimension": "business_year", "op": "=", "value": 2024},
        {"dimension": "product_category", "op": "=", "value": "Computers"},
    ],
}


def _task() -> dict[str, Any]:
    for t in json.loads(commerce.TASKS_PATH.read_text()):
        if t["id"] == TASK_ID:
            return t
    raise KeyError(TASK_ID)


def _money(x: Any) -> str:
    return "n/a" if x is None else f"{float(x):,.2f}"


def _by_key(table: Any) -> dict[str, float]:
    keys, vals = table.column(0).to_pylist(), table.column(1).to_pylist()
    return {str(k): float(v) for k, v in zip(keys, vals, strict=True)}


def _same(a: dict[str, float], b: dict[str, float]) -> bool:
    return a.keys() == b.keys() and all(abs(a[k] - b[k]) <= 0.01 + 1e-6 * abs(b[k]) for k in a)


def act_trap(engine: Any, session: Any, out: Out, task: dict[str, Any]) -> dict[str, float]:
    out.heading(1, "The trap", f"{TASK_ID}: {task['question']}")
    naive = engine.run(session, task["naive_sql"], task_id=TASK_ID)
    ref = engine.run(session, task["reference_sql"], task_id=TASK_ID)
    a, b = _by_key(naive.table), _by_key(ref.table)
    out.line(f"  {'segment'.ljust(10)} {'naive SQL'.rjust(18)} {'reference SQL'.rjust(18)}  ratio")
    for k in sorted(b):
        ratio = f"{a[k] / b[k]:.2f}x" if k in a and b[k] else "n/a"
        out.event(
            k,
            _money(a.get(k)).rjust(18),
            f"{_money(b[k]).rjust(18)}  {ratio}",
            "red" if not _same({k: a.get(k, 0.0)}, {k: b[k]}) else "",
        )
    checks = naive.checks or []
    out.line(f"  guard checks on the naive SQL ({len(checks)}):")
    for c in checks:
        out.line(f"    [{c['check']}] {c['message']}")
        out.line(f"      hint: {c['hint']}")
    out.takeaway("Same question, two numbers. Both queries run without error.")
    return b


def act_governed(box: ToolBox, out: Out, reference: dict[str, float], model: SemanticModel) -> str:
    out.heading(2, "Governed metric", "The same question, asked as a query_metrics request.")
    out.line("  request: " + json.dumps(REQUEST))
    r = box.query_metrics(REQUEST)
    if r["status"] != "ok":
        raise UkaiError("sql_error", f"query_metrics failed: {r['error']}")
    rec = r["receipt"]
    got = {str(row[0]): float(row[1]) for row in r["rows"]}
    for k in sorted(got):
        out.event(k, _money(got[k]).rjust(18), f"reference {_money(reference.get(k))}", "green")
    verdict = "equals" if _same(got, reference) else "DIFFERS FROM"
    out.line(f"  result {verdict} the reference SQL")
    out.line(f"  receipt: query_id={rec['query_id']} model_hash={rec['model_hash']}")
    out.line(f"           model {model.name} v{model.version}; outcome={rec['outcome']}")
    for n in rec["notes"]:
        out.line(f"           note: {n}")
    out.takeaway("The agent named a metric and a dimension; the engine wrote the SQL.")
    return str(r["query_id"])


def act_refusal(box: ToolBox, out: Out) -> None:
    out.heading(3, "Refusal", "shipping_revenue grouped by product_category.")
    out.line("  request: " + json.dumps(REFUSED))
    r = box.query_metrics(REFUSED)
    if r["status"] == "ok":
        out.line("  UNEXPECTED: the request was answered")
        return
    e = r["error"]
    out.event("refused", e["code"], e["message"], "red")
    out.line(f"  hint: {e['hint']}")
    out.takeaway("A shipping fee is per order: summing it per product line would count it twice.")


def act_line_filter(box: ToolBox, out: Out) -> None:
    out.heading(4, "Line filter", "Shipping revenue in 2024 on orders with a Computers item.")
    out.line("  request: " + json.dumps(LINE_FILTER))
    r = box.query_metrics(LINE_FILTER)
    if r["status"] != "ok":
        out.line(f"  refused: {r['error']}")
        return
    out.event("result", "shipping_revenue", _money(r["rows"][0][0]) if r["rows"] else "n/a")
    for n in r["receipt"]["notes"]:
        out.line(f"  receipt note: {n}")
    out.takeaway("The filter picks orders, not lines, so each order's fee is counted once.")


def act_audit(box: ToolBox, out: Out, query_id: str) -> None:
    out.heading(5, "Audit", f"explain_answer for act 2's query {query_id}.")
    r = box.explain_answer(query_id)
    if r["status"] != "ok":
        out.line(f"  refused: {r['error']}")
        return
    for ln in r["explanation"].splitlines():
        out.line("  " + ln)
    out.takeaway("The explanation is regenerated from the log row and checked against the model.")


def _open_source(db: str | None, tmp: Path, out: Out) -> Path | None:
    """The database file the engine will open (always inside tmp), or None after an error."""
    if db is None:
        path = tmp / "commerce.duckdb"
        out.line("  building a synthetic commerce database (SIMULATED data)...")
        commerce.prepare(path, base=None, n_orders=SYNTHETIC_ORDERS, truth_path=tmp / "truth.json")
        return path
    src = Path(db)
    if not src.is_file():
        print(f"error: no database at {src}", file=sys.stderr)
        return None
    copy = tmp / "work.duckdb"
    shutil.copyfile(src, copy)  # DuckDB cannot be opened read-only through the backend
    wal = src.with_name(src.name + ".wal")
    if wal.is_file():
        shutil.copyfile(wal, copy.with_name(copy.name + ".wal"))
    return copy


def run_demo(db: str | None, *, pace: float, out: Out) -> int:
    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.engine.api import AgentEngine

    tmp = Path(tempfile.mkdtemp(prefix=f"{_name.PACKAGE}-demo-commerce-"))
    engine = None
    try:
        t0 = time.perf_counter()
        label = "SIMULATED data" if db is None else f"working on a temporary copy of {db}"
        out.line(out.c("bold", f"{_name.PRODUCT} commerce demo") + f"  ({label}; no LLM calls)")
        path = _open_source(db, tmp, out)
        if path is None:
            return 1
        model, catalog = SemanticModel.load(SEMANTIC), Catalog.load(CATALOG_LEAN)
        try:
            engine = AgentEngine(DuckDBBackend(str(path)), state_dir=tmp / "state")
            engine.guards = catalog
            have = set(engine.backend.tables())
            missing = sorted({"orders", "order_lines", "stores", "currency_rates"} - have)
            if missing:
                print(
                    f"error: {db} is not a commerce database (missing {missing})", file=sys.stderr
                )
                return 1
            session = engine.session("demo")
            box = ToolBox(engine, session, row_cap=50, catalog=catalog, semantic=model)
            ref = act_trap(engine, session, out, _task())
            qid = act_governed(box, out, ref, model)
            act_refusal(box, out)
            act_line_filter(box, out)
            act_audit(box, out, qid)
        except UkaiError as e:
            print(f"error {e.code}: {e.message}", file=sys.stderr)
            return 1
        out.line(out.c("dim", f"  demo wall time {time.perf_counter() - t0:.0f} s"))
        return 0
    finally:
        if engine is not None:
            engine.close()
        shutil.rmtree(tmp, ignore_errors=True)
