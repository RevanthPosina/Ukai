"""Write-event log: the append-only record of every engine write (Phase 7).

One JSON object per line in <state_dir>/events.jsonl. Every engine write call gets exactly one
new event_id; a call that touches several tables or pools writes one row per table or pool under
that id. Queries never write events. Same discipline as the query log: serialized with a lock,
flushed per line, torn trailing lines ignored by readers, unknown keys ignored.

Tokens are backend snapshot ids (`table@token`, or `<base>+<pool>@token` inside a pool).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

EVENT_VERSION = 1
EVENT_FIELDS = (
    "v",
    "ts",
    "event_id",
    "kind",
    "agent_id",
    "pool_id",
    "table",
    "before_token",
    "after_token",
    "parent_pool",
    "pinned_tokens",  # {table: token} at create_pool / rebase; nested pools: parent's tokens
    "rows",
    "details",  # {} or a small JSON object
)
EVENT_KINDS = (
    "load_table",
    "append",
    "create_pool",
    "pool_append",
    "pool_delete",
    "pool_update",
    "merge",
    "rebase",
    "discard_pool",
    "gc",
)


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Read a JSON-lines file, skipping blank and torn lines. Missing file -> []."""
    rows: list[dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        return rows
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


class EventLog:
    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "events.jsonl"
        self._lock = threading.Lock()
        self._fh = open(self.path, "a", encoding="utf-8")  # noqa: SIM115 - closed in close()

    def append(self, rows: list[dict[str, Any]]) -> None:
        """Append rows atomically with respect to other writers (one flush for the batch)."""
        lines = []
        for row in rows:
            full = {k: row.get(k) for k in EVENT_FIELDS}
            full["v"] = EVENT_VERSION
            if full["details"] is None:
                full["details"] = {}
            lines.append(json.dumps(full, default=str))
        if not lines:
            return
        with self._lock:
            self._fh.write("\n".join(lines) + "\n")
            self._fh.flush()

    def read(self) -> list[dict[str, Any]]:
        with self._lock:
            self._fh.flush()
        return read_jsonl(self.path)

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()
