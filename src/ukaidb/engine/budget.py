"""Per-agent token buckets (scan rows) and the admission decision."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from ukaidb.engine.errors import UkaiError
from ukaidb.engine.session import AgentQuota, Session

HINT_SCAN = (
    "Add a filter on a selective column, project fewer columns, aggregate instead of "
    "returning raw rows, or call estimate first to check the cost."
)
HINT_RATE = (
    "This agent's scan-row quota is exhausted. Retry later, add a filter on a selective "
    "column, aggregate instead of returning raw rows, or call estimate first."
)


class TokenBucket:
    def __init__(
        self,
        capacity: int | None,
        refill_per_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.capacity = capacity
        self.refill_per_s = refill_per_s
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens = float(capacity) if capacity is not None else 0.0
        self._last = clock()

    def _available(self) -> float:
        if self.capacity is None:
            return float("inf")
        return min(
            float(self.capacity), self._tokens + (self._clock() - self._last) * self.refill_per_s
        )

    def available(self) -> float:
        with self._lock:
            return self._available()

    def can_admit(self, n: float) -> bool:
        with self._lock:
            return n <= self._available()

    def debit(self, n: float) -> None:
        """May drive the bucket negative: actual cost can exceed the estimate."""
        if self.capacity is None:
            return
        with self._lock:
            self._tokens = self._available() - n
            self._last = self._clock()


class BudgetManager:
    def __init__(
        self, default_quota: AgentQuota, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._default = default_quota
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, TokenBucket] = {}

    def set_quota(self, agent_id: str, quota: AgentQuota) -> None:
        with self._lock:
            self._buckets[agent_id] = TokenBucket(quota.capacity, quota.refill_per_s, self._clock)

    def bucket(self, agent_id: str) -> TokenBucket:
        with self._lock:
            b = self._buckets.get(agent_id)
            if b is None:
                q = self._default
                b = self._buckets[agent_id] = TokenBucket(q.capacity, q.refill_per_s, self._clock)
            return b

    def would_admit(self, session: Session, est_rows: int) -> bool:
        cap = session.budget.max_scan_rows
        if cap is not None and est_rows > cap:
            return False
        return self.bucket(session.agent_id).can_admit(est_rows)

    def admit(self, session: Session, est_rows: int) -> None:
        cap = session.budget.max_scan_rows
        if cap is not None and est_rows > cap:
            raise UkaiError(
                "budget_scan_rows",
                f"estimated {est_rows} scan rows exceeds the session limit of {cap}",
                estimated=est_rows,
                budget=cap,
                hint=HINT_SCAN,
            )
        b = self.bucket(session.agent_id)
        if not b.can_admit(est_rows):
            avail = int(b.available())
            raise UkaiError(
                "budget_agent_rate",
                f"estimated {est_rows} scan rows exceeds the {avail} currently available "
                f"to agent {session.agent_id}",
                estimated=est_rows,
                budget=avail,
                hint=HINT_RATE,
            )

    def debit(self, agent_id: str, rows: int) -> None:
        self.bucket(agent_id).debit(rows)
