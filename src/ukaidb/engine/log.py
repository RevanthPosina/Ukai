"""Query log: the append-only source of truth.

Cache, idempotency map, materializations (Phase 4) and scorecard rewards (Phase 3) must be
rebuildable from <state_dir>/query_log.jsonl plus <state_dir>/results/<query_id>.arrow.

One JSON object per line, one line per engine.run() call (including rejected/killed/error).
Writes are serialized with a lock and flushed per line. Readers must ignore unknown keys.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pyarrow as pa

LOG_VERSION = 1

LOG_SCHEMA = pa.schema(
    [
        ("v", pa.int32()),  # LOG_VERSION
        ("ts", pa.float64()),  # unix seconds, start of run()
        ("query_id", pa.string()),  # uuid4 hex, unique per run() call
        ("idempotency_key", pa.string()),  # nullable; caller-supplied
        ("agent_id", pa.string()),
        ("session_id", pa.string()),
        ("pool_id", pa.string()),  # nullable = main
        ("task_id", pa.string()),  # nullable
        ("sql", pa.string()),
        ("params", pa.string()),  # JSON array or null
        ("fp_exact", pa.string()),  # null if sql failed to parse
        ("fp_shape", pa.string()),
        ("cacheable", pa.bool_()),  # from Fingerprint; rebuild loads only cacheable rows
        ("snapshot_ids", pa.string()),  # JSON object table -> snapshot id
        ("outcome", pa.string()),  # executed|cache_hit|deduped|rejected|killed|error
        ("error_code", pa.string()),  # UkaiError.code or null
        ("est_scan_rows", pa.int64()),  # null if no estimate was made (cache hit, reject pre-plan)
        ("est_bytes", pa.int64()),
        ("actual_scan_rows", pa.int64()),  # null unless outcome == executed
        ("rows_returned", pa.int64()),
        ("duration_ms", pa.float64()),
        (
            "result_ref",
            pa.string(),
        ),  # results/<qid>.arrow holding the served result; null on failure
        ("served_from", pa.string()),  # query_id whose result was served (hit/dedup/replay)
        ("replay_of", pa.string()),  # set when served by idempotency key
        ("scorecard", pa.string()),  # JSON, Phase 3
        ("checks", pa.string()),  # JSON list of guard checks, Phase 10; null = guards off
        ("guard_ms", pa.float64()),  # time spent in the guards; null = guards off
        ("annotation", pa.string()),  # JSON dict from run(annotation=), Phase 11; null otherwise
    ]
)

LOG_FIELDS = tuple(LOG_SCHEMA.names)


class QueryLog:
    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.results_dir = self.state_dir / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "query_log.jsonl"
        self._lock = threading.Lock()
        self._fh = open(self.path, "a", encoding="utf-8")  # noqa: SIM115 - closed in close()

    def append(self, row: dict[str, Any]) -> None:
        full = {k: row.get(k) for k in LOG_FIELDS}
        full["v"] = LOG_VERSION
        line = json.dumps(full, default=str)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()

    def read(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        with self._lock:
            self._fh.flush()
            with open(self.path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue  # torn trailing line from a crash
        return rows

    def write_result(self, query_id: str, table: pa.Table) -> str:
        ref = f"results/{query_id}.arrow"
        final = self.state_dir / ref
        tmp = final.with_suffix(".arrow.tmp")
        with pa.OSFile(str(tmp), "wb") as sink, pa.ipc.new_file(sink, table.schema) as w:
            w.write_table(table)
        os.replace(tmp, final)
        return ref

    def load_result(self, ref: str) -> pa.Table:
        data = (self.state_dir / ref).read_bytes()
        return pa.ipc.open_file(pa.BufferReader(data)).read_all()

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()
