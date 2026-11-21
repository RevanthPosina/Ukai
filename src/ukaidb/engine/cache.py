"""Result cache (LRU, TTL, byte-bounded) and single-flight for identical in-flight queries."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa

CacheKey = tuple[str, tuple[tuple[str, str], ...], "str | None"]


def make_key(fp_exact: str, snapshot_ids: dict[str, str], pool_id: str | None) -> CacheKey:
    return (fp_exact, tuple(sorted(snapshot_ids.items())), pool_id)


@dataclass(frozen=True)
class CacheEntry:
    table: pa.Table
    query_id: str
    result_ref: str | None
    inserted_at: float
    nbytes: int


class ResultCache:
    def __init__(
        self,
        max_bytes: int,
        ttl_s: float,
        clock: Callable[[], float] = time.monotonic,
        on_drop: Callable[[CacheKey], None] | None = None,
    ) -> None:
        self.on_drop = on_drop  # called (under the cache lock) for every removed key
        self.max_bytes = max_bytes
        self.ttl_s = ttl_s
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[CacheKey, CacheEntry] = OrderedDict()
        self._bytes = 0

    def get(self, key: CacheKey) -> CacheEntry | None:
        with self._lock:
            e = self._entries.get(key)
            if e is None:
                return None
            if self._clock() - e.inserted_at > self.ttl_s:
                self._drop(key)
                return None
            self._entries.move_to_end(key)
            return e

    def peek(self, key: CacheKey) -> CacheEntry | None:
        """Like get() but read-only: no LRU reordering and no dropping of an expired entry."""
        with self._lock:
            e = self._entries.get(key)
            if e is None or self._clock() - e.inserted_at > self.ttl_s:
                return None
            return e

    def put(
        self,
        key: CacheKey,
        table: pa.Table,
        query_id: str,
        result_ref: str | None,
        inserted_at: float | None = None,
    ) -> bool:
        nbytes = table.nbytes
        if nbytes > self.max_bytes:
            return False
        entry = CacheEntry(
            table,
            query_id,
            result_ref,
            self._clock() if inserted_at is None else inserted_at,
            nbytes,
        )
        with self._lock:
            if key in self._entries:
                self._drop(key)
            self._entries[key] = entry
            self._bytes += nbytes
            while self._bytes > self.max_bytes and self._entries:
                self._drop(next(iter(self._entries)))
        return True

    def _drop(self, key: CacheKey) -> None:
        e = self._entries.pop(key)
        self._bytes -= e.nbytes
        if self.on_drop is not None:
            self.on_drop(key)

    def purge_pool(self, pool_id: str) -> int:
        with self._lock:
            doomed = [k for k in self._entries if k[2] == pool_id]
            for k in doomed:
                self._drop(k)
            return len(doomed)

    def stats(self) -> tuple[int, int]:
        with self._lock:
            return len(self._entries), self._bytes


@dataclass
class Flight:
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None
    leader_id: str | None = None  # query id of the leader (for explain)


class SingleFlight:
    """The first caller for a key leads; later callers wait on the leader's flight."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flights: dict[Hashable, Flight] = {}

    def join_or_lead(self, key: Hashable, leader_id: str | None = None) -> tuple[bool, Flight]:
        with self._lock:
            f = self._flights.get(key)
            if f is not None:
                return False, f
            f = Flight(leader_id=leader_id)
            self._flights[key] = f
            return True, f

    def peek(self, key: Hashable) -> Flight | None:
        """The in-flight flight for `key`, without joining or registering anything."""
        with self._lock:
            return self._flights.get(key)

    def finish(
        self,
        key: Hashable,
        flight: Flight,
        result: Any = None,
        error: BaseException | None = None,
    ) -> None:
        """Leader only. Removes the key first so later callers start a fresh flight."""
        with self._lock:
            if self._flights.get(key) is flight:
                del self._flights[key]
        flight.result = result
        flight.error = error
        flight.event.set()
