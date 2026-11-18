"""Session contract: who is asking, under which budget, in which pool."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

Role = Literal["reader", "writer"]  # writer may write only into its own pool


@dataclass(frozen=True)
class Budget:
    """Per-session hard limits. None = unlimited.

    max_scan_rows: admission check on estimated scan rows (Plan.est_rows).
    max_wall_ms: watchdog interrupts the running statement at this limit.
    max_rows_returned: post-execution check on result size.
    """

    max_scan_rows: int | None = None
    max_wall_ms: int | None = None
    max_rows_returned: int | None = None


@dataclass(frozen=True)
class AgentQuota:
    """Per-agent token bucket in scan rows. capacity=None disables it.

    Admission needs est_rows <= available. After execution the bucket is debited by
    actual_scan_rows (est_rows if actual is unknown). Cache hits, dedup joins and
    idempotent replays cost nothing. Refill is continuous at refill_per_s.
    """

    capacity: int | None = None
    refill_per_s: float = 0.0


@dataclass
class Session:
    agent_id: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    budget: Budget = field(default_factory=Budget)
    role: Role = "reader"
    pool_id: str | None = None  # None = main (production) data
