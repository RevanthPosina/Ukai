"""DuckLake implementation of the Backend protocol, with pinned pools (Pools v2).

Storage: a DuckLake catalog `<root>/meta.ducklake` (DuckDB `ducklake` extension) with Parquet
data under `<root>/files/`. User tables live in schema `lake.data` (`lake.main` is kept empty on
purpose, see _cursor). Everything the backend itself needs (snapshot tokens, the pool registry,
pool deltas and tombstones, pool views) lives in the same catalog, so one transaction covers a
data change and its bookkeeping (merge is all-or-nothing).

Snapshot ids: each write to a table bumps that table's token (persisted in `__ukai_snapshots`,
together with the DuckLake version the token corresponds to). snapshot_id() reads an in-memory
mirror of the registry that is updated only after a transaction commits.

Pools (every pool, nested or not, has the same shape per table):
  * sources: (layer, relation, version) list. A root pool has one source, layer 0 = the main
    table `AT (VERSION => v)` where v is the DuckLake version of the table's current token.
    A nested pool's sources are its parent's sources plus the parent's delta table at the
    DuckLake version current at child creation. Row identity inside a pool = (layer, rowid):
    DuckLake rowids are stable across versions, so tombstones can point at pinned rows.
  * tombstones: a table `__tomb_<t>(layer, rid, op)` in the pool schema, created on the first
    delete; op is 'delete' or 'update' (a table without the column, from an older lake, is
    migrated on its next write and reads as 'delete').
    A nested pool also references its ancestors' tombstone tables `AT (VERSION => v)`.
  * delta: a table `__delta_<t>` in the pool schema, created on the first append/update.
    Deleting a delta row just deletes it from the delta.
  * view `pool_<id>.<t>` = union of every source anti-joined on its tombstones, plus the delta.
    Pool sessions read through it with search_path = pool schema only (and the empty
    `main`), so a pool never sees tables created in main after it.
  Nothing is copied: create_pool writes registry rows and views (and for a nested pool the
  parent's state is pinned by reference with DuckLake time travel, not by copying tombstones).
  Empty tombstone/delta tables are created lazily, so create_pool adds no Parquet files (small
  registry rows are inlined into the catalog: DATA_INLINING_ROW_LIMIT).

Not supported: merge_pool / rebase_pool of nested pools (NotImplementedError). Row-level
conflicts: merge, rebase and check_pool compare every layer-0 tombstoned row at the pool's
pinned version (time travel) with current main by rowid, using hash of all user columns:
update_differs, update_deleted, delete_missing, table_replaced (docs/DECISIONS.md, 8A). DuckLake
keeps the rowid on an in-place UPDATE, so a row changed in main is detected by content.

External access: after setup, lock_down() sets allowed_directories to the lake's files/ folder
and then enable_external_access=false (DuckLake needs to read and write its own Parquet files;
the metadata file is allowed automatically because it is attached). Agents still only get single
SELECTs through the engine safety checker.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from ._common import (
    _check_pool,
    _check_table,
    _pool_schema,
    _q,
    _token,
    _walk_plan,
    derive_arrow,
    profiled_scan_rows,
)
from .base import BackendSQLError, ExecResult, Interrupted, MergeConflict, Plan, ScanNode

_CAT = "lake"
_DATA = "data"  # schema of the user tables; lake.main stays empty (see _cursor)
_META = "ukai"  # schema of the registry tables
_REG_SNAP = f"{_CAT}.{_META}.snapshots"
_REG_POOLS = f"{_CAT}.{_META}.pools"
_REG_PT = f"{_CAT}.{_META}.pool_tables"
_INLINE_ROWS = 1000
_MAX_REPORT_ROWS = 20


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _main_rel(t: str) -> str:
    return f"{_CAT}.{_DATA}.{_q(t)}"


def _pool_rel(pool_id: str, prefix: str, t: str) -> str:
    return f"{_CAT}.{_q(_pool_schema(pool_id))}.{_q(prefix + t)}"


def _at(rel: str, version: int, alias: str = "s") -> str:
    return f"{rel} AS {alias} AT (VERSION => {version})"


@dataclass(frozen=True)
class _PT:
    """One table of one pool."""

    sources: tuple[tuple[int, str, int], ...]  # (layer, relation, DuckLake version)
    tombs: tuple[tuple[str, int], ...]  # ancestors' tombstone tables, pinned (relation, version)
    own_tomb: bool
    own_delta: bool
    layer: int  # layer number of this pool's own delta
    base_ref: str  # snapshot-id prefix of the pinned base ("t@<token>" or the parent's id)
    base_gen: int  # generation of the main table when pinned (root pools)
    token: str  # bumps on every write to this pool table

    def to_json(self) -> str:
        return json.dumps(
            {
                "sources": [list(s) for s in self.sources],
                "tombs": [list(s) for s in self.tombs],
                "own_tomb": self.own_tomb,
                "own_delta": self.own_delta,
                "layer": self.layer,
                "base_gen": self.base_gen,
            }
        )

    @classmethod
    def from_row(cls, spec: str, base_ref: str, token: str) -> _PT:
        d = json.loads(spec)
        return cls(
            tuple((int(a), str(b), int(c)) for a, b, c in d["sources"]),
            tuple((str(a), int(b)) for a, b in d["tombs"]),
            bool(d["own_tomb"]),
            bool(d["own_delta"]),
            int(d["layer"]),
            base_ref,
            int(d["base_gen"]),
            token,
        )


@dataclass(frozen=True)
class _Pool:
    parent: str | None
    tables: dict[str, _PT]


@dataclass
class _Tx:
    """State changes staged by a transaction; applied to the mirror after COMMIT."""

    backend: DuckLakeBackend
    _nv: int | None = None
    tok: dict[str, tuple[str, int, int]] = field(default_factory=dict)  # token, version, gen
    pools: dict[str, _Pool | None] = field(default_factory=dict)

    @property
    def nv(self) -> int:
        """The DuckLake version this transaction will create."""
        if self._nv is None:
            self._nv = self.backend._version() + 1
        return self._nv

    def pool(self, pool_id: str) -> _Pool:
        st = self.pools[pool_id] if pool_id in self.pools else self.backend._pools.get(pool_id)
        if st is None:
            raise KeyError(f"pool {pool_id}")
        return st


def copy_lake(src: str | Path, dst: str | Path) -> Path:
    """Copy a lake (catalog and Parquet files, not the engine state dir) to `dst` so the copy can
    be changed without touching the original. The catalog stores its data path as an absolute
    path, so the copy's path is rewritten. `src` must not be open for writing elsewhere."""
    import shutil

    src, dst = Path(src).resolve(), Path(dst).resolve()
    dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / "meta.ducklake", dst / "meta.ducklake")
    shutil.copytree(src / "files", dst / "files", dirs_exist_ok=True)
    con = duckdb.connect(str(dst / "meta.ducklake"))
    try:
        con.execute(
            "UPDATE ducklake_metadata SET value = ? WHERE key = 'data_path'",
            [str(dst / "files") + "/"],
        )
    finally:
        con.close()
    return dst


class DuckLakeBackend:
    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()
        self._files = self._root / "files"
        self._files.mkdir(parents=True, exist_ok=True)
        self._con = duckdb.connect(":memory:")
        self._cursors: dict[str, Any] = {}
        self._lock = threading.Lock()  # guards _cursors
        self._admin = threading.RLock()  # serializes everything touching self._con and the mirror
        self._tok: dict[str, tuple[str, int, int]] = {}  # table -> (token, version, gen)
        self._pools: dict[str, _Pool] = {}
        with self._admin:
            try:
                self._con.execute("LOAD ducklake")
            except duckdb.Error:
                self._con.execute("INSTALL ducklake")
                self._con.execute("LOAD ducklake")
            meta = self._root / "meta.ducklake"
            self._con.execute(
                f"ATTACH {_lit('ducklake:' + str(meta))} AS {_CAT} "
                f"(DATA_PATH {_lit(str(self._files) + '/')}, "
                f"DATA_INLINING_ROW_LIMIT {_INLINE_ROWS})"
            )
            self._con.execute(f"USE {_CAT}")
            for schema in (_DATA, _META):
                self._con.execute(f"CREATE SCHEMA IF NOT EXISTS {_CAT}.{schema}")
            self._con.execute(
                f"CREATE TABLE IF NOT EXISTS {_REG_SNAP}"
                "(name VARCHAR, token VARCHAR, version BIGINT, gen BIGINT)"
            )
            self._con.execute(
                f"CREATE TABLE IF NOT EXISTS {_REG_POOLS}(pool_id VARCHAR, parent VARCHAR)"
            )
            self._con.execute(
                f"CREATE TABLE IF NOT EXISTS {_REG_PT}"
                "(pool_id VARCHAR, tbl VARCHAR, spec VARCHAR, base_ref VARCHAR, token VARCHAR)"
            )
            self._load_mirror()

    # ---- registry mirror ----

    def _load_mirror(self) -> None:
        for name, token, version, gen in self._con.execute(
            f"SELECT name, token, version, gen FROM {_REG_SNAP}"
        ).fetchall():
            self._tok[name] = (token, int(version), int(gen))
        parents = dict(self._con.execute(f"SELECT pool_id, parent FROM {_REG_POOLS}").fetchall())
        tables: dict[str, dict[str, _PT]] = {p: {} for p in parents}
        for pool_id, tbl, spec, base_ref, token in self._con.execute(
            f"SELECT pool_id, tbl, spec, base_ref, token FROM {_REG_PT}"
        ).fetchall():
            tables.setdefault(pool_id, {})[tbl] = _PT.from_row(spec, base_ref, token)
        for pool_id, parent in parents.items():
            self._pools[pool_id] = _Pool(parent, tables.get(pool_id, {}))

    def _version(self) -> int:
        rows = self._con.execute(
            f"SELECT max(snapshot_id) FROM ducklake_snapshots({_lit(_CAT)})"
        ).fetchall()
        return int(rows[0][0])

    @contextmanager
    def _txn(self) -> Iterator[_Tx]:
        """Admin lock + one DuckLake transaction (= one new version). Staged registry changes
        reach the in-memory mirror only after the commit succeeded."""
        with self._admin:
            tx = _Tx(self)
            self._con.execute("BEGIN TRANSACTION")
            try:
                yield tx
                self._con.execute("COMMIT")
            except BaseException:
                try:
                    self._con.execute("ROLLBACK")
                except duckdb.Error:
                    pass
                raise
            self._tok.update(tx.tok)
            for pool_id, st in tx.pools.items():
                if st is None:
                    self._pools.pop(pool_id, None)
                else:
                    self._pools[pool_id] = st

    def _with_arrow(self, data: pa.Table, fn: Any) -> Any:
        tmp = f"__ukai_tmp_{uuid.uuid4().hex}"
        self._con.register(tmp, data)
        try:
            return fn(_q(tmp))
        finally:
            self._con.unregister(tmp)

    def _count(self, sql: str, params: list | None = None) -> int:
        rows = self._con.execute(sql, params).fetchall()  # fetchall: never leave a result open
        return int(rows[0][0]) if rows else 0

    # ---- sessions ----

    def _cursor(self, pool_id: str | None) -> Any:
        with self._admin:
            cur = self._con.cursor()
        try:
            # DuckDB always searches the default catalog's `main` schema in addition to the
            # search_path. lake.main is kept empty, so a pool session (search_path = its pool
            # schema) cannot fall through to unpinned main tables.
            cur.execute(f"USE {_CAT}")
            schema = _DATA if pool_id is None else _pool_schema(pool_id)
            cur.execute(f"SET search_path = {_lit(schema)}")
        except duckdb.Error as e:
            cur.close()
            raise BackendSQLError(str(e)) from e
        return cur

    def open_session(self, session_id: str, pool_id: str | None = None) -> None:
        if pool_id is not None:
            _check_pool(pool_id)
        cur = self._cursor(pool_id)
        try:
            cur.execute("PRAGMA enable_profiling='no_output'")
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
            table=table, actual_scan_rows=profiled_scan_rows(cur), duration_ms=duration_ms
        )

    def explain(self, sql: str, pool_id: str | None = None, params: list | None = None) -> Plan:
        if pool_id is not None:
            _check_pool(pool_id)
        cur = self._cursor(pool_id)
        try:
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
        return derive_arrow(source, sql)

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
            return sorted(self._tok)

    def snapshot_id(self, table: str, pool_id: str | None = None) -> str:
        t = table.lower()
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            tok = self._tok.get(t)
            if tok is None:
                raise KeyError(table)
            if pool_id is None:
                return f"{t}@{tok[0]}"
            st = self._pools.get(pool_id)
            pt = st.tables.get(t) if st is not None else None
            if pt is None:
                raise KeyError(f"{table} (pool {pool_id})")
            return f"{pt.base_ref}+{pool_id}@{pt.token}"

    def table_rows(self, table: str, pool_id: str | None = None) -> int:
        """Row count as seen from the pool, from metadata only: the sum of the pinned source
        counts minus tombstones plus the delta (no scan, no view)."""
        t = table.lower()
        if pool_id is not None:
            _check_pool(pool_id)
        with self._admin:
            if t not in self._tok:
                raise KeyError(table)
            if pool_id is None:
                parts = [f"(SELECT count(*) FROM {_main_rel(t)})"]
            else:
                st = self._pools.get(pool_id)
                pt = st.tables.get(t) if st is not None else None
                if pt is None:
                    raise KeyError(f"{table} (pool {pool_id})")
                parts = [f"(SELECT count(*) FROM {_at(r, v)})" for _, r, v in pt.sources]
                parts += [f"-(SELECT count(*) FROM {_at(r, v)})" for r, v in pt.tombs]
                if pt.own_tomb:
                    parts.append(f"-(SELECT count(*) FROM {_pool_rel(pool_id, '__tomb_', t)})")
                if pt.own_delta:
                    parts.append(f"(SELECT count(*) FROM {_pool_rel(pool_id, '__delta_', t)})")
            sql = "SELECT " + " + ".join(parts)
            try:
                return self._count(sql.replace("+ -", "- "))
            except duckdb.Error as e:
                raise BackendSQLError(str(e)) from e

    # ---- admin writes ----

    def _bump(self, tx: _Tx, t: str, replace_table: bool = False) -> None:
        old = self._tok.get(t)
        gen = 0 if old is None else old[2] + (1 if replace_table else 0)
        new = (_token(), tx.nv, gen)
        if old is None:
            self._con.execute(f"INSERT INTO {_REG_SNAP} VALUES (?, ?, ?, ?)", [t, *new])
        else:
            self._con.execute(
                f"UPDATE {_REG_SNAP} SET token = ?, version = ?, gen = ? WHERE name = ?",
                [*new, t],
            )
        tx.tok[t] = new

    def load_table(self, name: str, data: pa.Table) -> None:
        t = _check_table(name)
        try:
            with self._txn() as tx:
                self._with_arrow(
                    data,
                    lambda src: self._con.execute(
                        f"CREATE OR REPLACE TABLE {_main_rel(t)} AS SELECT * FROM {src}"
                    ),
                )
                self._bump(tx, t, replace_table=True)
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e

    def append(self, name: str, data: pa.Table) -> None:
        t = _check_table(name)
        with self._admin:
            if t not in self._tok:
                raise KeyError(name)
            try:
                with self._txn() as tx:
                    self._with_arrow(
                        data,
                        lambda src: self._con.execute(
                            f"INSERT INTO {_main_rel(t)} BY NAME SELECT * FROM {src}"
                        ),
                    )
                    self._bump(tx, t)
            except duckdb.Error as e:
                raise BackendSQLError(str(e)) from e

    # ---- pools: SQL builders ----

    @staticmethod
    def _tomb_sources(pool_id: str, t: str, pt: _PT, layer: int) -> str | None:
        """SELECT of the tombstoned rowids of `layer` (ancestors' pinned plus own), or None."""
        parts = [f"SELECT rid FROM {_at(r, v, 'x')} WHERE layer = {layer}" for r, v in pt.tombs]
        if pt.own_tomb:
            parts.append(
                f"SELECT rid FROM {_pool_rel(pool_id, '__tomb_', t)} WHERE layer = {layer}"
            )
        return " UNION ALL ".join(parts) if parts else None

    def _live(self, pool_id: str, t: str, pt: _PT, layer: int, rel: str, ver: int) -> str:
        """FROM clause of one source layer with its tombstoned rows removed (alias s)."""
        src = _at(rel, ver)
        tomb = self._tomb_sources(pool_id, t, pt, layer)
        if tomb is None:
            return src
        return f"{src} ANTI JOIN ({tomb}) AS k ON k.rid = s.rowid"

    def _view_sql(self, pool_id: str, t: str, pt: _PT) -> str:
        parts = [
            f"SELECT s.* FROM {self._live(pool_id, t, pt, layer, rel, ver)}"
            for layer, rel, ver in pt.sources
        ]
        if pt.own_delta:
            parts.append(f"SELECT * FROM {_pool_rel(pool_id, '__delta_', t)}")
        return " UNION ALL ".join(parts)

    def _make_view(self, pool_id: str, t: str, pt: _PT) -> None:
        view = f"{_CAT}.{_q(_pool_schema(pool_id))}.{_q(t)}"
        self._con.execute(f"CREATE OR REPLACE VIEW {view} AS {self._view_sql(pool_id, t, pt)}")

    def _save_pt(self, tx: _Tx, pool_id: str, t: str, old: _PT, new: _PT, *, new_row: bool) -> _PT:
        """Persist a changed pool table: registry row, view if its structure changed, mirror."""
        new = replace(new, token=_token())
        if new_row or (new.own_tomb, new.own_delta, new.sources) != (
            old.own_tomb,
            old.own_delta,
            old.sources,
        ):
            self._make_view(pool_id, t, new)
        row = [new.to_json(), new.base_ref, new.token]
        if new_row:
            self._con.execute(f"INSERT INTO {_REG_PT} VALUES (?, ?, ?, ?, ?)", [pool_id, t, *row])
        else:
            self._con.execute(
                f"UPDATE {_REG_PT} SET spec = ?, base_ref = ?, token = ? "
                "WHERE pool_id = ? AND tbl = ?",
                [*row, pool_id, t],
            )
        st = tx.pool(pool_id)
        tx.pools[pool_id] = _Pool(st.parent, {**st.tables, t: new})
        return new

    def _ensure(self, pool_id: str, t: str, pt: _PT, tomb: bool, delta: bool) -> _PT:
        """Create the pool's tombstone/delta tables for t if missing; returns the new spec."""
        if tomb and not pt.own_tomb:
            self._con.execute(
                f"CREATE TABLE {_pool_rel(pool_id, '__tomb_', t)}"
                "(layer INTEGER, rid BIGINT, op VARCHAR)"
            )
            pt = replace(pt, own_tomb=True)
        elif tomb and not self._tomb_has_op(pool_id, t):
            self._con.execute(
                f"ALTER TABLE {_pool_rel(pool_id, '__tomb_', t)} ADD COLUMN op VARCHAR"
            )
        if delta and not pt.own_delta:
            _, rel, ver = pt.sources[0]
            self._con.execute(
                f"CREATE TABLE {_pool_rel(pool_id, '__delta_', t)} AS "
                f"SELECT * FROM {_at(rel, ver)} LIMIT 0"
            )
            pt = replace(pt, own_delta=True)
        return pt

    def _tomb_has_op(self, pool_id: str, t: str) -> bool:
        rows = self._con.execute(
            f"DESCRIBE SELECT * FROM {_pool_rel(pool_id, '__tomb_', t)}"
        ).fetchall()
        return any(r[0] == "op" for r in rows)

    def _need(self, tx: _Tx, pool_id: str, table: str) -> tuple[str, _Pool, _PT]:
        _check_pool(pool_id)
        t = table.lower()
        st = tx.pool(pool_id)  # KeyError: unknown pool
        pt = st.tables.get(t)
        if pt is None:
            raise KeyError(table)
        return t, st, pt

    # ---- pools ----

    def pools(self) -> list[str]:
        with self._admin:
            return list(self._pools)

    def create_pool(self, pool_id: str, parent: str | None = None) -> None:
        _check_pool(pool_id)
        if parent is not None:
            _check_pool(parent)
        with self._txn() as tx:
            if pool_id in self._pools:
                raise ValueError(f"pool {pool_id} already exists")
            pstate = tx.pool(parent) if parent is not None else None  # KeyError if unknown
            v_now = self._version()
            self._con.execute(f"CREATE SCHEMA {_CAT}.{_q(_pool_schema(pool_id))}")
            self._con.execute(f"INSERT INTO {_REG_POOLS} VALUES (?, ?)", [pool_id, parent])
            tx.pools[pool_id] = _Pool(parent, {})
            for t in sorted(self._tok):
                if pstate is None:
                    # pin at the lake's current version, not the version of the last engine
                    # write, so a root pool also sees writes from outside the engine
                    token, _, gen = self._tok[t]
                    pt = _PT(
                        ((0, _main_rel(t), v_now),), (), False, False, 1, f"{t}@{token}", gen, ""
                    )
                else:
                    ppt = pstate.tables.get(t)
                    if ppt is None:
                        continue  # table created in main after the parent pinned
                    sources, tombs = ppt.sources, ppt.tombs
                    if ppt.own_delta:
                        sources += ((ppt.layer, _pool_rel(parent, "__delta_", t), v_now),)
                    if ppt.own_tomb:
                        tombs += ((_pool_rel(parent, "__tomb_", t), v_now),)
                    base_ref = f"{ppt.base_ref}+{parent}@{ppt.token}"
                    pt = _PT(
                        sources, tombs, False, False, ppt.layer + 1, base_ref, ppt.base_gen, ""
                    )
                self._save_pt(tx, pool_id, t, pt, pt, new_row=True)

    def discard_pool(self, pool_id: str) -> None:
        _check_pool(pool_id)
        with self._txn() as tx:
            if pool_id not in self._pools:
                return
            # Children keep reading this pool's tables by DuckLake version (time travel).
            self._con.execute(f"DROP SCHEMA IF EXISTS {_CAT}.{_q(_pool_schema(pool_id))} CASCADE")
            self._con.execute(f"DELETE FROM {_REG_PT} WHERE pool_id = ?", [pool_id])
            self._con.execute(f"DELETE FROM {_REG_POOLS} WHERE pool_id = ?", [pool_id])
            tx.pools[pool_id] = None

    def pool_append(self, pool_id: str, table: str, data: pa.Table) -> None:
        with self._txn() as tx:
            t, _, pt = self._need(tx, pool_id, table)
            new = self._ensure(pool_id, t, pt, False, True)
            self._with_arrow(
                data,
                lambda src: self._con.execute(
                    f"INSERT INTO {_pool_rel(pool_id, '__delta_', t)} BY NAME SELECT * FROM {src}"
                ),
            )
            self._save_pt(tx, pool_id, t, pt, new, new_row=False)

    def _columns(self, pt: _PT) -> list[str]:
        _, rel, ver = pt.sources[0]
        rows = self._con.execute(f"DESCRIBE SELECT * FROM {_at(rel, ver)}").fetchall()
        return [r[0] for r in rows]

    def pool_delete(self, pool_id: str, table: str, where: str) -> int:
        try:
            with self._txn() as tx:
                t, _, pt = self._need(tx, pool_id, table)
                new = self._ensure(pool_id, t, pt, True, False)
                n = self._delete_rows(pool_id, t, new, where)
                self._save_pt(tx, pool_id, t, pt, new, new_row=False)
                return n
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e

    def _delete_rows(self, pool_id: str, t: str, pt: _PT, where: str) -> int:
        n = 0
        if pt.own_delta:
            n += self._count(f"DELETE FROM {_pool_rel(pool_id, '__delta_', t)} WHERE ({where})")
        tomb = _pool_rel(pool_id, "__tomb_", t)
        for layer, rel, ver in pt.sources:
            frm = self._live(pool_id, t, pt, layer, rel, ver)
            n += self._count(
                f"INSERT INTO {tomb} SELECT {layer}, s.rowid, 'delete' FROM {frm} WHERE ({where})"
            )
        return n

    def pool_update(
        self, pool_id: str, table: str, assignments: list[tuple[str, str]], where: str
    ) -> int:
        try:
            with self._txn() as tx:
                t, _, pt = self._need(tx, pool_id, table)
                cols = self._columns(pt)
                by_lower = {c.lower(): c for c in cols}
                sets: dict[str, str] = {}
                for col, expr in assignments:
                    real = by_lower.get(col.lower())
                    if real is None:
                        raise BackendSQLError(f"unknown column {col!r} in table {table}")
                    sets[real] = expr
                if not sets:
                    raise BackendSQLError("pool_update needs at least one assignment")
                new = self._ensure(pool_id, t, pt, True, True)
                delta = _pool_rel(pool_id, "__delta_", t)
                tomb = _pool_rel(pool_id, "__tomb_", t)
                n = 0
                if pt.own_delta:  # rows already in the delta are updated in place, first
                    assign = ", ".join(f"{_q(c)} = ({e})" for c, e in sets.items())
                    n += self._count(f"UPDATE {delta} SET {assign} WHERE ({where})")
                select = ", ".join(
                    f"({sets[c]}) AS {_q(c)}" if c in sets else f"s.{_q(c)}" for c in cols
                )
                for layer, rel, ver in new.sources:
                    frm = self._live(pool_id, t, new, layer, rel, ver)
                    self._con.execute(
                        f"INSERT INTO {delta} BY NAME SELECT {select} FROM {frm} WHERE ({where})"
                    )
                    n += self._count(
                        f"INSERT INTO {tomb} SELECT {layer}, s.rowid, 'update' FROM {frm} "
                        f"WHERE ({where})"
                    )
                self._save_pt(tx, pool_id, t, pt, new, new_row=False)
                return n
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e

    def pool_diff(self, pool_id: str, table: str) -> dict[str, pa.Table]:
        """added = the pool's delta rows; removed = pinned rows its tombstones hide."""
        _check_pool(pool_id)
        t = table.lower()
        with self._admin:
            st = self._pools.get(pool_id)
            if st is None:
                raise KeyError(f"pool {pool_id}")
            pt = st.tables.get(t)
            if pt is None:
                raise KeyError(table)
            _, rel0, ver0 = pt.sources[0]
            empty = f"SELECT * FROM {_at(rel0, ver0)} LIMIT 0"
            try:
                if pt.own_delta:
                    added = self._con.sql(
                        f"SELECT * FROM {_pool_rel(pool_id, '__delta_', t)}"
                    ).to_arrow_table()
                else:
                    added = self._con.sql(empty).to_arrow_table()
                if pt.own_tomb:
                    tomb = _pool_rel(pool_id, "__tomb_", t)
                    parts = [
                        f"SELECT s.* FROM {_at(rel, ver)} SEMI JOIN {tomb} AS k "
                        f"ON k.layer = {layer} AND k.rid = s.rowid"
                        for layer, rel, ver in pt.sources
                    ]
                    removed = self._con.sql(" UNION ALL ".join(parts)).to_arrow_table()
                else:
                    removed = self._con.sql(empty).to_arrow_table()
            except duckdb.Error as e:
                raise BackendSQLError(str(e)) from e
            return {"added": added, "removed": removed}

    # ---- pools: conflict detection (8A) ----

    def _work(self, pool_id: str, st: _Pool) -> dict[str, tuple[int, int]]:
        """Tables the pool wrote: table -> (tombstones, delta rows)."""
        work: dict[str, tuple[int, int]] = {}
        for t, pt in st.tables.items():
            nt = (
                self._count(f"SELECT count(*) FROM {_pool_rel(pool_id, '__tomb_', t)}")
                if pt.own_tomb
                else 0
            )
            nd = (
                self._count(f"SELECT count(*) FROM {_pool_rel(pool_id, '__delta_', t)}")
                if pt.own_delta
                else 0
            )
            if nt or nd:
                work[t] = (nt, nd)
        return work

    def _moved(self, st: _Pool, work: dict[str, tuple[int, int]]) -> list[str]:
        """Written tables whose main snapshot token moved since the pool pinned them."""
        moved = []
        for t in sorted(work):
            cur = self._tok.get(t)
            if cur is None or f"{t}@{cur[0]}" != st.tables[t].base_ref:
                moved.append(t)
        return moved

    def _row_check(
        self, pool_id: str, st: _Pool, skip_delete_missing: bool
    ) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
        """Classify every layer-0 tombstone: the row at the pool's pinned version vs current
        main, by rowid and hash of all user columns. Returns (report, skipped per table).
        Under skip_delete_missing, if delete_missing is the only conflict type it is dropped from
        the report and counted in `skipped`; otherwise the report lists every type."""
        counts: dict[str, int] = {}
        rows: list[dict[str, Any]] = []
        skipped: dict[str, dict[str, int]] = {}

        def add(t: str, rid: int, typ: str, op: str) -> None:
            if typ == "delete_missing":
                d = skipped.setdefault(t, {})
                d["delete_missing"] = d.get("delete_missing", 0) + 1
            counts[typ] = counts.get(typ, 0) + 1
            if len(rows) < _MAX_REPORT_ROWS:
                rows.append({"table": t, "rid": int(rid), "type": typ, "pool_op": op})

        for t in sorted(st.tables):
            pt = st.tables[t]
            if not pt.own_tomb:
                continue
            tomb = _pool_rel(pool_id, "__tomb_", t)
            op = "k.op" if self._tomb_has_op(pool_id, t) else "'delete'"
            cur = self._tok.get(t)
            if cur is None or cur[2] != pt.base_gen:
                found = self._con.execute(
                    f"SELECT k.rid, coalesce({op}, 'delete') FROM {tomb} k "
                    "WHERE k.layer = 0 ORDER BY k.rid"
                ).fetchall()
                for rid, o in found:
                    add(t, rid, "table_replaced", o)
                continue
            _, rel, ver = pt.sources[0]
            cols = ", ".join(_q(c) for c in self._columns(pt))
            only = f"WHERE rowid IN (SELECT rid FROM {tomb} WHERE layer = 0)"
            found = self._con.execute(
                f"SELECT k.rid, coalesce({op}, 'delete'), "
                "CASE WHEN m.rid IS NULL THEN 'gone' WHEN m.h <> b.h THEN 'differs' "
                "ELSE 'same' END "
                f"FROM {tomb} k "
                f"JOIN (SELECT rowid AS rid, hash({cols}) AS h FROM {_at(rel, ver)} {only}) b "
                "ON b.rid = k.rid "
                f"LEFT JOIN (SELECT rowid AS rid, hash({cols}) AS h FROM {_main_rel(t)} {only}) m "
                "ON m.rid = k.rid WHERE k.layer = 0 ORDER BY k.rid"
            ).fetchall()
            for rid, o, state in found:
                if state == "differs":
                    add(t, rid, "update_differs", o)
                elif state == "gone":
                    add(t, rid, "update_deleted" if o == "update" else "delete_missing", o)
        if not skip_delete_missing:
            skipped = {}
        elif set(counts) <= {"delete_missing"}:
            counts, rows = {}, []  # only delete_missing was dropped; nothing blocks
        else:  # another type blocks, so everything aborts: report all types, skip nothing
            skipped = {}
        report = {"moved_tables": [], "conflicts": counts, "rows": rows}
        return report, skipped

    @staticmethod
    def _conflict_msg(pool_id: str, report: dict[str, Any]) -> str:
        bits = []
        if report["moved_tables"]:
            bits.append(f"table(s) {', '.join(report['moved_tables'])} changed in main")
        if report["conflicts"]:
            bits.append(
                "row conflicts "
                + ", ".join(f"{k}={v}" for k, v in sorted(report["conflicts"].items()))
            )
        return f"pool {pool_id} conflicts with main: " + "; ".join(bits)

    def _root_state(self, tx: _Tx, pool_id: str, what: str) -> _Pool:
        st = tx.pool(pool_id)
        if st.parent is not None:
            raise NotImplementedError(f"{what} a nested pool is not supported")
        return st

    def pool_check(self, pool_id: str, skip_delete_missing: bool = False) -> dict[str, Any]:
        """Dry run of merge: the conflict report, changing nothing."""
        _check_pool(pool_id)
        with self._admin:
            st = self._pools.get(pool_id)
            if st is None:
                raise KeyError(f"pool {pool_id}")
            if st.parent is not None:
                raise NotImplementedError("checking a nested pool is not supported")
            try:
                report, _ = self._row_check(pool_id, st, skip_delete_missing)
                report["moved_tables"] = self._moved(st, self._work(pool_id, st))
            except duckdb.Error as e:
                raise BackendSQLError(str(e)) from e
            return report

    def pool_merge(
        self, pool_id: str, skip_delete_missing: bool = False
    ) -> dict[str, dict[str, Any]]:
        _check_pool(pool_id)
        try:
            with self._txn() as tx:
                st = self._root_state(tx, pool_id, "merging")
                work = self._work(pool_id, st)
                report, skipped = self._row_check(pool_id, st, skip_delete_missing)
                report["moved_tables"] = self._moved(st, work)
                if report["moved_tables"] or report["conflicts"]:
                    raise MergeConflict(self._conflict_msg(pool_id, report), report)
                out: dict[str, dict[str, Any]] = {}
                for t, (nt, nd) in work.items():
                    removed = added = 0
                    nskip = skipped.get(t, {}).get("delete_missing", 0)
                    if nt:
                        tomb = _pool_rel(pool_id, "__tomb_", t)
                        removed = self._count(
                            f"DELETE FROM {_main_rel(t)} "
                            f"WHERE rowid IN (SELECT rid FROM {tomb} WHERE layer = 0)"
                        )
                        if removed != nt - nskip:
                            raise MergeConflict(
                                f"table {t}: {nt - nskip - removed} deleted rows are gone"
                            )
                    if nd:
                        delta = _pool_rel(pool_id, "__delta_", t)
                        added = self._count(
                            f"INSERT INTO {_main_rel(t)} BY NAME SELECT * FROM {delta}"
                        )
                    self._bump(tx, t)
                    out[t] = {"added": added, "removed": removed}
                    if nskip:
                        out[t]["skipped"] = skipped[t]
                self._con.execute(f"DROP SCHEMA {_CAT}.{_q(_pool_schema(pool_id))} CASCADE")
                self._con.execute(f"DELETE FROM {_REG_PT} WHERE pool_id = ?", [pool_id])
                self._con.execute(f"DELETE FROM {_REG_POOLS} WHERE pool_id = ?", [pool_id])
                tx.pools[pool_id] = None
                return out
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e

    def pool_rebase(
        self, pool_id: str, skip_delete_missing: bool = False
    ) -> dict[str, dict[str, Any]]:
        """Re-pin a root pool to current main, keeping its tombstones and delta. Raises
        MergeConflict (nothing changed) on a row-level conflict; with skip_delete_missing the
        tombstones of rows already deleted in main are dropped and counted in the result."""
        _check_pool(pool_id)
        try:
            with self._txn() as tx:
                st = self._root_state(tx, pool_id, "rebasing")
                report, skipped = self._row_check(pool_id, st, skip_delete_missing)
                if report["conflicts"]:
                    raise MergeConflict(self._conflict_msg(pool_id, report), report)
                for t in skipped:  # only delete_missing rows are absent from main now
                    self._con.execute(
                        f"DELETE FROM {_pool_rel(pool_id, '__tomb_', t)} AS k WHERE k.layer = 0 "
                        f"AND NOT EXISTS (SELECT 1 FROM {_main_rel(t)} m WHERE m.rowid = k.rid)"
                    )
                v_now = self._version()
                for t in sorted(self._tok):
                    token, _, gen = self._tok[t]
                    old = st.tables.get(t)
                    base = (0, _main_rel(t), v_now)
                    if old is None:
                        pt = _PT((base,), (), False, False, 1, f"{t}@{token}", gen, "")
                        self._save_pt(tx, pool_id, t, pt, pt, new_row=True)
                    else:
                        new = replace(old, sources=(base,), base_ref=f"{t}@{token}", base_gen=gen)
                        self._save_pt(tx, pool_id, t, old, new, new_row=False)
                return {t: {"skipped": v} for t, v in skipped.items()}
        except duckdb.Error as e:
            raise BackendSQLError(str(e)) from e

    # ---- lifecycle ----

    def lock_down(self) -> None:
        """Disable external file/network access (engine decides when). DuckLake must still read
        and write its own Parquet files, so the files/ folder stays allowed; everything else,
        including other paths and URLs, is blocked."""
        with self._admin:
            self._con.execute(f"SET allowed_directories = [{_lit(str(self._files) + '/')}]")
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
