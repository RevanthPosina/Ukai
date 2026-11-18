"""DuckDB implementation of the Backend protocol.

One admin connection owns all writes; every session gets its own cursor (own search_path,
own profiling state, own interrupt handle). Pools are schemas holding a private delta table
per base table plus a view that overlays base UNION ALL delta.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import duckdb
import pyarrow as pa

from .base import BackendSQLError, ExecResult, Interrupted, Plan, ScanNode

_POOL_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_DELTA_PREFIX = "__delta_"
_SNAP_TABLE = "__ukai_snapshots"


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
        if table.startswith(_DELTA_PREFIX):
            table = table[len(_DELTA_PREFIX) :]  # pool delta scans report as the base table
        est = _estimate(extra)
        out.append(ScanNode(table=table, est_rows=est if cap is None else min(est, cap)))
    for child in kids:
        _walk_plan(child, out, ops, cap, xps)


class DuckDBBackend:
    def __init__(self, path: str | None = None) -> None:
        self._con = duckdb.connect(path if path is not None else ":memory:")
        self._cursors: dict[str, Any] = {}
        self._lock = threading.Lock()  # guards _cursors
        self._admin = threading.RLock()  # serializes everything touching self._con
        with self._admin:
            self._con.execute(
                f"CREATE TABLE IF NOT EXISTS main.{_SNAP_TABLE}"
                "(name VARCHAR PRIMARY KEY, token VARCHAR)"
            )

    # ---- sessions ----

    def open_session(self, session_id: str, pool_id: str | None = None) -> None:
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            cur = self._con.cursor()
        try:
            cur.execute("PRAGMA enable_profiling='no_output'")
            if pool_id is not None:
                cur.execute(f"SET search_path = '{_pool_schema(pool_id)},main'")
        except duckdb.Error as e:
            cur.close()
            raise BackendSQLError(str(e)) from e
        with self._lock:
            old = self._cursors.pop(session_id, None)
            self._cursors[session_id] = cur
        if old is not None:
            old.close()

    def close_session(self, session_id: str) -> None:
        with self._lock:
            cur = self._cursors.pop(session_id, None)
        if cur is not None:
            cur.close()

    # ---- reads ----

    def execute(self, session_id: str, sql: str, params: list | None = None) -> ExecResult:
        with self._lock:
            cur = self._cursors[session_id]  # KeyError for unknown sessions
        t0 = time.perf_counter()
        try:
            rel = cur.sql(sql, params=params) if params else cur.sql(sql)
            table = rel.to_arrow_table() if rel is not None else pa.table({})
        except duckdb.InterruptException as e:
            raise Interrupted(str(e)) from e
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e
        duration_ms = (time.perf_counter() - t0) * 1000.0
        return ExecResult(
            table=table, actual_scan_rows=self._profiled_scan_rows(cur), duration_ms=duration_ms
        )

    @staticmethod
    def _profiled_scan_rows(cur: Any) -> int | None:
        try:
            info = json.loads(cur.get_profiling_information(format="json"))
            ops = info.get("operator")
            if ops is None:
                return None
            return sum(_scan_rows(op) for op in ops)
        except Exception:
            return None

    def explain(self, sql: str, pool_id: str | None = None, params: list | None = None) -> Plan:
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            cur = self._con.cursor()
        try:
            if pool_id is not None:
                cur.execute(f"SET search_path = '{_pool_schema(pool_id)},main'")
            rows = cur.execute(f"EXPLAIN (FORMAT JSON) {sql}", params).fetchall()
            plan = json.loads(rows[0][1])
            cols = cur.execute(f"DESCRIBE {sql}", params).fetchall()
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e
        finally:
            cur.close()
        nodes: list[ScanNode] = []
        ops: list[str] = []
        xps: list[tuple[int, int]] = []
        for root in plan:
            _walk_plan(root, nodes, ops, None, xps)
        return Plan(
            scan_nodes=tuple(nodes),
            est_rows=sum(n.est_rows for n in nodes),
            output_columns=tuple(str(c[0]) for c in cols),
            operators=tuple(ops),
            cross_products=tuple(xps),
        )

    def derive(self, source: pa.Table, sql: str) -> pa.Table:
        """Run `sql` over `source` registered as view `cached`, on a throwaway private
        in-memory connection (no agent session, no base table, no file access)."""
        con = duckdb.connect(":memory:")
        try:
            con.register("cached", source)
            con.execute("SET enable_external_access = false")
            return con.sql(sql).to_arrow_table()
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e
        finally:
            con.close()

    def interrupt(self, session_id: str) -> None:
        with self._lock:
            cur = self._cursors.get(session_id)
        if cur is not None:
            try:
                cur.interrupt()
            except duckdb.Error:
                pass

    def tables(self) -> list[str]:
        with self._admin:
            return self._tables_locked()

    def _tables_locked(self) -> list[str]:
        rows = self._con.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_catalog = current_database() "
            "AND table_type = 'BASE TABLE' ORDER BY table_name"
        ).fetchall()
        return [r[0] for r in rows if not r[0].startswith("__")]

    # ---- snapshots ----

    def _set_token(self, key: str) -> None:
        self._con.execute(
            f"INSERT OR REPLACE INTO main.{_SNAP_TABLE} VALUES (?, ?)", [key, _token()]
        )

    def _get_token(self, key: str) -> str | None:
        rows = self._con.execute(
            f"SELECT token FROM main.{_SNAP_TABLE} WHERE name = ?", [key]
        ).fetchall()  # fetchall, not fetchone: an undrained result blocks the connection
        return rows[0][0] if rows else None

    def snapshot_id(self, table: str, pool_id: str | None = None) -> str:
        t = table.lower()
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            base = self._get_token(f"table:{t}")
            if base is None or t not in self._tables_locked():
                raise KeyError(table)
            if pool_id is None:
                return f"{t}@{base}"
            delta = self._get_token(f"pool:{pool_id}:{t}")
            if delta is None:
                raise KeyError(f"{table} (pool {pool_id})")
            return f"{t}@{base}+{pool_id}@{delta}"

    def table_rows(self, table: str, pool_id: str | None = None) -> int:
        """Row count of a table as seen from the pool (base + pool delta). KeyError if unknown."""
        t = table.lower()
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            if t not in self._tables_locked():
                raise KeyError(table)
            cur = self._con.cursor()
        try:
            if pool_id is not None:
                cur.execute(f"SET search_path = '{_pool_schema(pool_id)},main'")
            return int(cur.execute(f"SELECT count(*) FROM {_q(t)}").fetchall()[0][0])
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e
        finally:
            cur.close()

    # ---- admin writes ----

    @contextmanager
    def _txn(self) -> Iterator[None]:
        """Admin lock + one transaction: a data change and its tokens commit together."""
        with self._admin:
            self._con.execute("BEGIN TRANSACTION")
            try:
                yield
            except BaseException:
                self._con.execute("ROLLBACK")
                raise
            self._con.execute("COMMIT")

    def _with_arrow(self, data: pa.Table, fn: Any) -> None:
        tmp = f"__ukai_tmp_{uuid.uuid4().hex}"
        self._con.register(tmp, data)
        try:
            fn(_q(tmp))
        finally:
            self._con.unregister(tmp)

    def load_table(self, name: str, data: pa.Table) -> None:
        t = _check_table(name)
        with self._txn():
            self._with_arrow(
                data,
                lambda src: self._con.execute(
                    f"CREATE OR REPLACE TABLE main.{_q(t)} AS SELECT * FROM {src}"
                ),
            )
            self._set_token(f"table:{t}")
            for pool_id in self._pools_locked():
                self._ensure_pool_table(pool_id, t)

    def append(self, name: str, data: pa.Table) -> None:
        t = _check_table(name)
        with self._txn():
            if t not in self._tables_locked():
                raise KeyError(name)
            self._with_arrow(
                data,
                lambda src: self._con.execute(
                    f"INSERT INTO main.{_q(t)} BY NAME SELECT * FROM {src}"
                ),
            )
            self._set_token(f"table:{t}")

    # ---- pools ----

    def _pools_locked(self) -> list[str]:
        rows = self._con.execute(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE catalog_name = current_database() AND schema_name LIKE 'pool\\_%' ESCAPE '\\' "
            "ORDER BY schema_name"
        ).fetchall()
        return [r[0][len("pool_") :] for r in rows]

    def _ensure_pool_table(self, pool_id: str, t: str) -> None:
        """Create (or repair) the delta table and overlay view for base table t in a pool."""
        schema = _q(_pool_schema(pool_id))
        delta = f"{schema}.{_q(_DELTA_PREFIX + t)}"
        base = f"main.{_q(t)}"
        base_cols = self._con.execute(f"SELECT name, type FROM pragma_table_info('{t}')").fetchall()
        exists = self._con.execute(
            "SELECT count(*) FROM duckdb_tables() WHERE database_name = current_database() "
            "AND schema_name = ? AND table_name = ?",
            [_pool_schema(pool_id), _DELTA_PREFIX + t],
        ).fetchall()[0][0]
        compatible = False
        if exists:
            delta_cols = self._con.execute(
                "SELECT name, type FROM pragma_table_info(?)",
                [f"{_pool_schema(pool_id)}.{_DELTA_PREFIX + t}"],
            ).fetchall()
            compatible = delta_cols == base_cols
        if not compatible:
            self._con.execute(f"CREATE OR REPLACE TABLE {delta} AS SELECT * FROM {base} LIMIT 0")
            self._set_token(f"pool:{pool_id}:{t}")
        elif self._get_token(f"pool:{pool_id}:{t}") is None:
            self._set_token(f"pool:{pool_id}:{t}")
        self._con.execute(
            f"CREATE OR REPLACE VIEW {schema}.{_q(t)} AS "
            f"SELECT * FROM {base} UNION ALL SELECT * FROM {delta}"
        )

    def create_pool(self, pool_id: str) -> None:
        _check_pool(pool_id)
        with self._txn():
            self._con.execute(f"CREATE SCHEMA {_q(_pool_schema(pool_id))}")
            for t in self._tables_locked():
                self._ensure_pool_table(pool_id, t)

    def discard_pool(self, pool_id: str) -> None:
        _check_pool(pool_id)
        with self._txn():
            self._con.execute(f"DROP SCHEMA IF EXISTS {_q(_pool_schema(pool_id))} CASCADE")
            self._con.execute(
                f"DELETE FROM main.{_SNAP_TABLE} WHERE name LIKE ? ESCAPE '\\'",
                [f"pool:{pool_id}:%".replace("_", "\\_")],
            )

    def pool_append(self, pool_id: str, table: str, data: pa.Table) -> None:
        _check_pool(pool_id)
        t = _check_table(table)
        with self._txn():
            if pool_id not in self._pools_locked():
                raise KeyError(f"pool {pool_id}")
            if t not in self._tables_locked():
                raise KeyError(table)
            delta = f"{_q(_pool_schema(pool_id))}.{_q(_DELTA_PREFIX + t)}"
            self._with_arrow(
                data,
                lambda src: self._con.execute(f"INSERT INTO {delta} BY NAME SELECT * FROM {src}"),
            )
            self._set_token(f"pool:{pool_id}:{t}")

    def pools(self) -> list[str]:
        with self._admin:
            return self._pools_locked()

    # ---- lifecycle ----

    def lock_down(self) -> None:
        """Disable external file/network access on the admin connection (engine decides when)."""
        with self._admin:
            self._con.execute("SET enable_external_access = false")

    def close(self) -> None:
        with self._lock:
            cursors = list(self._cursors.values())
            self._cursors.clear()
        for cur in cursors:
            try:
                cur.close()
            except duckdb.Error:
                pass
        with self._admin:
            self._con.close()
