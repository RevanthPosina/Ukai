"""Pre-execution cost estimate via the backend's EXPLAIN."""

from __future__ import annotations

from ukaidb.backend.base import Backend, BackendSQLError, Plan
from ukaidb.engine.errors import UkaiError


def estimate(
    backend: Backend, sql: str, pool_id: str | None = None, params: list | None = None
) -> Plan:
    try:
        return backend.explain(sql, pool_id, params)
    except BackendSQLError as e:
        raise UkaiError(
            "sql_error", str(e), hint="Fix the SQL: check table and column names."
        ) from e


def estimator_error(est: int | None, actual: int | None) -> float | None:
    """Relative error of the estimate: (est - actual) / max(actual, 1)."""
    if est is None or actual is None:
        return None
    return (est - actual) / max(actual, 1)
