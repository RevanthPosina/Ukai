"""Value types shared by engine modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

import pyarrow as pa

Outcome = Literal["executed", "cache_hit", "deduped", "derived", "rejected", "killed", "error"]


@dataclass(frozen=True)
class Fingerprint:
    exact: str  # 16 hex chars; equal iff canonical ASTs (+params) are equal
    shape: str  # 16 hex chars; literals and params replaced by placeholders
    tables: frozenset[str]  # base tables referenced (lowercase, CTE names excluded)
    cacheable: bool  # False for nondeterministic queries (random(), now(), unseeded SAMPLE)
    canonical: str = ""  # canonical JSON used for `exact` (debugging only)


@dataclass(frozen=True)
class Provenance:
    query_id: str
    fp_exact: str
    snapshot_ids: dict[str, str]
    pool_id: str | None


@dataclass
class QueryResult:
    table: pa.Table
    outcome: Outcome  # executed | cache_hit | deduped | derived
    provenance: Provenance
    est_scan_rows: int | None
    actual_scan_rows: int | None
    duration_ms: float
    scorecard: dict[str, Any] | None = None  # Phase 3
    replay_of: str | None = None  # query_id of the original when served by idempotency key
    extra: dict[str, Any] = field(default_factory=dict)
    checks: list[dict[str, Any]] | None = None  # Phase 10: semantic guards; None = guards off
