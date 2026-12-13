"""Structured, agent-readable errors. Agents get to_dict(); never a raw traceback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# code -> retryable (with a cheaper rewrite, or later)
CODES: dict[str, bool] = {
    "budget_scan_rows": True,  # estimate exceeds session max_scan_rows
    "budget_agent_rate": True,  # agent token bucket empty; retry later
    "killed_wall_time": True,  # watchdog interrupted at max_wall_ms
    "killed": False,  # explicit engine.kill(session)
    "result_too_large": True,  # rows_returned > max_rows_returned
    "forbidden_statement": False,  # non-SELECT, file access, multi-statement, pool snooping
    "idempotency_conflict": False,  # same key reused with different sql/params
    "unknown_pool": False,
    "merge_conflict": True,  # main moved or a row conflicts; details has the report
    "sql_error": True,  # parse/bind/runtime error from the backend
    "bad_metric_request": False,  # unknown metric/dimension/field, bad op or value (see hint)
    "bad_semantic_request": False,  # semantic-layer request refused before the engine (see hint)
}


@dataclass
class UkaiError(Exception):
    code: str
    message: str
    estimated: int | None = None
    budget: int | None = None
    hint: str | None = None
    query_id: str | None = None
    details: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.code not in CODES:
            raise ValueError(f"unknown error code {self.code}")
        super().__init__(f"{self.code}: {self.message}")

    @property
    def retryable(self) -> bool:
        return CODES[self.code]

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["retryable"] = self.retryable
        return d
