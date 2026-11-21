"""Backend contract. Agent, engine and bench code depend only on this module.

DuckDB is the first implementation; DataFusion or Rust can replace it later.
Contract rules (enforced by tests/test_backend_contract.py):
  * One isolated execution context (cursor) per session_id. interrupt(sid) cancels only
    the statement running in that session; other sessions keep running.
  * "scan rows" = rows emitted by scan operators after pushed-down filters. Plan.est_rows
    and ExecResult.actual_scan_rows use the same definition so estimator error is meaningful.
  * snapshot_id(table, pool_id) is globally unique per data version: it changes on every
    write to the table (or to the pool's delta), and a fresh database never reuses an id
    from another database. Ids are persisted with the database file.
  * Plan.operators lists every physical operator name in the plan (upper case, pre-order),
    e.g. ("PROJECTION", "SEQ_SCAN", "CROSS_PRODUCT"), so engine lint stays backend-agnostic.
    Plan.est_rows is LIMIT-aware: when only streaming operators sit between a LIMIT and a
    scan, that scan's estimate is capped at the limit (plus offset); blocking operators
    (aggregate, sort/top-n, join, distinct, window, set operations) stop the cap.
  * table_rows(table, pool_id) is the current row count of a table as seen from a pool; it
    is cheap (metadata) and does not go through execute().
  * derive(source, sql) runs `sql` over an in-memory Arrow table registered under the view name
    `cached`, on a private connection or cursor. It is thread-safe, never touches agent
    sessions or base tables, and returns the result as an Arrow table (BackendSQLError on
    failure). The engine uses it to answer a query from a cached result (derivation cache).
  * execute() runs read statements for agents. Writes go through the admin/pool methods,
    which bump snapshot ids.
  * Pools v2 (pinned pools; docs/DECISIONS.md "Phase 5 contracts"): a pool is pinned to the base
    state it was created from (main at creation, or the parent pool's state for nested pools), so
    later writes to main never show up in it. Its state = pinned base minus tombstones plus a
    private delta. pool_delete / pool_update / pool_diff / pool_merge / pool_rebase and
    create_pool(parent=...) are v2-only: DuckDBBackend (Phase 1 overlay pools, append-only)
    raises NotImplementedError for them; DuckLakeBackend implements them. Backends receive
    already-validated predicate and SET text from the engine and never see agent SQL otherwise.
  * pool_merge is atomic (all tables or none) and raises MergeConflict, applying nothing, when a
    written table's main version moved since the pool pinned it, or when a row-level check of
    the pool's tombstones finds a conflict (update_differs, update_deleted, delete_missing,
    table_replaced). pool_rebase runs the same row check; pool_check is the side-effect-free
    version (docs/DECISIONS.md "Phase 8 contracts", 8A).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import pyarrow as pa


@dataclass(frozen=True)
class ScanNode:
    table: str  # unqualified table name, lowercase
    est_rows: int


@dataclass(frozen=True)
class Plan:
    scan_nodes: tuple[ScanNode, ...]
    est_rows: int  # sum of scan_nodes est_rows
    est_bytes: int | None = None  # Phase 4: from Parquet row-group metadata
    output_columns: tuple[str, ...] = ()
    operators: tuple[str, ...] = ()  # physical operator names, upper case, pre-order
    # estimated input rows (left, right) of every cross product; lint warns only when both > 1
    cross_products: tuple[tuple[int, int], ...] = ()


@dataclass
class ExecResult:
    table: pa.Table
    actual_scan_rows: int | None  # from profiling; None if unavailable
    duration_ms: float
    extra: dict[str, Any] = field(default_factory=dict)


class Interrupted(Exception):
    """Raised by execute() when the session's statement was interrupted."""


class MergeConflict(Exception):
    """Raised by pool_merge()/pool_rebase() when main moved under the pool's changes.

    `report` = {"moved_tables": [...], "conflicts": {type: n}, "rows": [{"table", "rid", "type",
    "pool_op"}]} (rows capped at 20); see docs/DECISIONS.md "Phase 8 contracts" (8A)."""

    def __init__(self, message: str, report: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.report: dict[str, Any] = report or {"moved_tables": [], "conflicts": {}, "rows": []}


class BackendSQLError(Exception):
    """Raised by execute()/explain() for parse, bind or runtime SQL errors."""


@runtime_checkable
class Backend(Protocol):
    # sessions
    def open_session(self, session_id: str, pool_id: str | None = None) -> None: ...
    def close_session(self, session_id: str) -> None: ...

    # reads
    def execute(self, session_id: str, sql: str, params: list | None = None) -> ExecResult: ...
    def explain(self, sql: str, pool_id: str | None = None, params: list | None = None) -> Plan: ...
    def interrupt(self, session_id: str) -> None: ...  # no-op if idle or unknown
    def snapshot_id(self, table: str, pool_id: str | None = None) -> str: ...
    def table_rows(self, table: str, pool_id: str | None = None) -> int: ...  # KeyError if unknown
    def tables(self) -> list[str]: ...  # base tables visible to agents
    def derive(self, source: pa.Table, sql: str) -> pa.Table: ...  # sql over source as `cached`

    # admin writes (bump snapshot ids)
    def load_table(self, name: str, data: pa.Table) -> None: ...  # create or replace
    def append(self, name: str, data: pa.Table) -> None: ...

    # pools (overlay or pinned, see the module docstring)
    def create_pool(self, pool_id: str, parent: str | None = None) -> None: ...
    def discard_pool(self, pool_id: str) -> None: ...
    def pool_append(self, pool_id: str, table: str, data: pa.Table) -> None: ...
    def pools(self) -> list[str]: ...

    # pools v2 (predicate/assignment text is pre-validated by the engine)
    def pool_delete(self, pool_id: str, table: str, where: str) -> int: ...
    def pool_update(
        self, pool_id: str, table: str, assignments: list[tuple[str, str]], where: str
    ) -> int: ...
    def pool_diff(self, pool_id: str, table: str) -> dict[str, pa.Table]: ...  # added, removed
    # {table: {added, removed}}; under skip_delete_missing a table that dropped tombstones also
    # has "skipped": {"delete_missing": n}
    def pool_merge(
        self, pool_id: str, skip_delete_missing: bool = False
    ) -> dict[str, dict[str, Any]]: ...
    # {table: {"skipped": {...}}} for tables whose tombstones were dropped, else {}
    def pool_rebase(
        self, pool_id: str, skip_delete_missing: bool = False
    ) -> dict[str, dict[str, Any]]: ...
    # dry run: the MergeConflict report (moved_tables, conflicts, rows) after the policy
    def pool_check(self, pool_id: str, skip_delete_missing: bool = False) -> dict[str, Any]: ...

    def close(self) -> None: ...
