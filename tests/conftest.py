from __future__ import annotations

import threading
import time

import pytest

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench.synthetic import make_big, make_trips
from ukaidb.engine.api import AgentEngine

N_TRIPS = 50_000
N_BIG = 1_000_000
# Runaway query: 1e12 pair comparisons; never finishes on a laptop.
RUNAWAY = "SELECT count(*) FROM big a, big b WHERE (a.x + b.x) % 1000003 = -1"


class CountingBackend(DuckDBBackend):
    """Counts execute() calls and can add latency. Also proves the Backend seam is swappable."""

    def __init__(self, *a, delay_s: float = 0.0, **kw):
        super().__init__(*a, **kw)
        self.delay_s = delay_s
        self.executions = 0
        self._lock = threading.Lock()

    def execute(self, session_id, sql, params=None):
        with self._lock:
            self.executions += 1
        if self.delay_s:
            time.sleep(self.delay_s)
        return super().execute(session_id, sql, params)


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


def seed(engine: AgentEngine) -> None:
    engine.load_table("trips", make_trips(N_TRIPS, seed=1))
    engine.load_table("big", make_big(N_BIG))


@pytest.fixture
def backend():
    b = CountingBackend()
    yield b


@pytest.fixture
def engine(backend, tmp_path):
    e = AgentEngine(backend, state_dir=tmp_path / "state")
    seed(e)
    yield e
    e.close()


def fresh(engine_backend: DuckDBBackend, sql: str):
    """Ground truth: execute directly on the backend, bypassing every engine layer."""
    sid = f"fresh-{time.monotonic_ns()}"
    engine_backend.open_session(sid)
    try:
        return engine_backend.execute(sid, sql).table
    finally:
        engine_backend.close_session(sid)
