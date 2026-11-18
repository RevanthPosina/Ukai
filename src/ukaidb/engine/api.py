"""AgentEngine: the one public API. CLI, MCP, bench and agents call only this.

run() pipeline (order is part of the contract):
  1. safety check (engine/safety.py)          -> forbidden_statement
  2. fingerprint (engine/fingerprint.py)      -> sql_error if unparsable
  3. snapshot ids of referenced tables, resolved in the session's pool
  4. idempotency: key seen with a successful result -> return it (replay_of set),
     even if snapshots changed since; same key with different sql/params -> conflict
  5. cache lookup (key = fp_exact, snapshot ids, pool_id)  -> cache_hit, zero cost
  6. single-flight join: identical key in flight -> wait, outcome deduped, zero cost.
     If the leader ended rejected/killed, the follower retries steps 5-9 once itself.
  7. explain -> est_scan_rows; admission vs Budget.max_scan_rows and AgentQuota
  8. execute with wall-time watchdog (interrupt at max_wall_ms)
  9. rows_returned check, debit quota by actual (or est), store result + cache entry
 10. append exactly one log row for this call, whatever the outcome
Errors raise UkaiError (with query_id set) after being logged.
"""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa

from ukaidb.backend.base import Backend
from ukaidb.engine.session import AgentQuota, Budget, Role, Session
from ukaidb.engine.types import QueryResult


class AgentEngine:
    def __init__(
        self,
        backend: Backend | None = None,  # default: in-memory DuckDBBackend
        state_dir: str | Path | None = None,  # default: a fresh temp dir
        *,
        cache_max_bytes: int = 256 * 1024 * 1024,
        cache_ttl_s: float = 3600.0,
        cache_enabled: bool = True,
        default_quota: AgentQuota = AgentQuota(),
        clock=None,  # callable -> float seconds; default time.monotonic (tests inject)
        rebuild: bool = True,  # rebuild cache + idempotency map from the log at startup
    ) -> None:
        raise NotImplementedError

    # sessions
    def session(
        self,
        agent_id: str,
        budget: Budget | None = None,
        role: Role = "reader",
        pool_id: str | None = None,
        session_id: str | None = None,
    ) -> Session:
        raise NotImplementedError

    def close_session(self, session: Session) -> None:
        raise NotImplementedError

    def set_quota(self, agent_id: str, quota: AgentQuota) -> None:
        raise NotImplementedError

    # queries
    def run(
        self,
        session: Session,
        sql: str,
        params: list | None = None,
        *,
        idempotency_key: str | None = None,
        task_id: str | None = None,
    ) -> QueryResult:
        raise NotImplementedError

    def estimate(self, session: Session, sql: str) -> dict:
        """Dry run: {fp_exact, fp_shape, est_scan_rows, scan_nodes, cached, would_admit}."""
        raise NotImplementedError

    def kill(self, session: Session) -> None:
        """Interrupt the session's running statement; it fails with code 'killed'."""
        raise NotImplementedError

    # admin data (bumps snapshots)
    def load_table(self, name: str, data: pa.Table) -> None:
        raise NotImplementedError

    def append(self, name: str, data: pa.Table) -> None:
        raise NotImplementedError

    # pools
    def create_pool(self, name: str) -> str:
        raise NotImplementedError

    def discard_pool(self, pool_id: str) -> None:
        raise NotImplementedError

    def pool_write(self, session: Session, table: str, data: pa.Table) -> None:
        """Append to the session's pool delta. Requires role 'writer' and a pool session."""
        raise NotImplementedError

    # log
    def read_log(self) -> list[dict]:
        raise NotImplementedError

    def rebuild_from_log(self) -> int:
        """Reload cache entries whose snapshots are still current; return count loaded."""
        raise NotImplementedError

    def stats(self) -> dict:
        """{cache_entries, cache_bytes, executions, cache_hits, deduped}."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError
