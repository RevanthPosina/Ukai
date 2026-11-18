"""Helpers shared by the DuckDB-family backends (duckdb.py and ducklake.py): identifier checks,
plan walking (est_rows, operators, cross products), profiling and derive()."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import duckdb
import pyarrow as pa

from .base import BackendSQLError, ScanNode

_POOL_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_DELTA_PREFIX = "__delta_"
_TOMB_PREFIX = "__tomb_"


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _pool_schema(pool_id: str) -> str:
    return f"pool_{pool_id}"


def _check_pool(pool_id: str) -> str:
    if not isinstance(pool_id, str) or not _POOL_RE.match(pool_id):
        raise ValueError(f"invalid pool id {pool_id!r}: expected [a-z0-9_]{{1,32}}")
    return pool_id


def _check_table(name: str) -> str:
    n = name.lower()
    if not _TABLE_RE.match(n) or n.startswith("__"):
        raise ValueError(f"invalid table name {name!r}")
    return n


def _token() -> str:
    return uuid.uuid4().hex


def _scan_rows(node: dict[str, Any]) -> int:
    """Sum rows emitted by scan operators in a profiling tree."""
    total = 0
    if "SCAN" in str(node.get("type", "")).upper():
        rows = node.get("intermediate_rows", node.get("operator_cardinality", 0))
        total += int(rows or 0)
    for child in node.get("children", []) or []:
        total += _scan_rows(child)
    return total


def _estimate(extra: dict[str, Any]) -> int:
    m = re.search(r"\d+", str(extra.get("Estimated Cardinality", "")))
    return int(m.group()) if m else 0


# Operators that stream rows through without needing the whole input: a LIMIT above only
# these can stop the scan early. Everything else (aggregate, sort, join, distinct, window,
# union...) is treated as blocking and stops the cap.
_STREAMING = ("PROJECTION", "FILTER")


def _is_streaming(name: str) -> bool:
    return name in _STREAMING or "SCAN" in name


def _limit_of(extra: Any) -> int | None:
    """Rows a LIMIT node can ask for (limit + offset), or None if not a plain row count."""
    if not isinstance(extra, dict):
        return None
    try:
        n = int(str(extra["Limit"]).strip())
        off = int(str(extra.get("Offset", 0)).strip())
    except (KeyError, ValueError):
        return None
    return n + off if n >= 0 and off >= 0 else None


def _walk_plan(
    node: dict[str, Any],
    out: list[ScanNode],
    ops: list[str],
    cap: int | None = None,
    xps: list[tuple[int, int]] | None = None,
) -> None:
    name = str(node.get("name", "")).upper()
    extra = node.get("extra_info")
    ops.append(name)
    kids = node.get("children", []) or []
    if name == "CROSS_PRODUCT" and xps is not None and len(kids) == 2:
        ests = [k.get("extra_info") for k in kids]
        a, b = (_estimate(e) if isinstance(e, dict) else 0 for e in ests)
        xps.append((a, b))
    if name in ("LIMIT", "STREAMING_LIMIT"):
        lim = _limit_of(extra)
        if lim is not None:
            cap = lim if cap is None else min(cap, lim)
    elif not _is_streaming(name):
        cap = None  # blocking operator: everything below must be read in full
    if "SCAN" in name and isinstance(extra, dict) and "Table" in extra:
        table = str(extra["Table"]).split(".")[-1].strip('"').lower()
        for prefix in (_DELTA_PREFIX, _TOMB_PREFIX):
            if table.startswith(prefix):  # pool delta/tombstone scans report as the base table
                table = table[len(prefix) :]
                break
        est = _estimate(extra)
        out.append(ScanNode(table=table, est_rows=est if cap is None else min(est, cap)))
    for child in kids:
        _walk_plan(child, out, ops, cap, xps)


def profiled_scan_rows(cur: Any) -> int | None:
    """Rows emitted by scan operators in the cursor's last profiled statement, or None."""
    try:
        info = json.loads(cur.get_profiling_information(format="json"))
        ops = info.get("operator")
        if ops is None:
            return None
        return sum(_scan_rows(op) for op in ops)
    except Exception:
        return None


def derive_arrow(source: pa.Table, sql: str) -> pa.Table:
    """Run `sql` over `source` registered as view `cached`, on a throwaway private in-memory
    connection (no agent session, no base table, no file access)."""
    con = duckdb.connect(":memory:")
    try:
        con.register("cached", source)
        con.execute("SET enable_external_access = false")
        return con.sql(sql).to_arrow_table()
    except duckdb.Error as e:
        raise BackendSQLError(str(e)) from e
    finally:
        con.close()
