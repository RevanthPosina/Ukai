"""Query log: the append-only source of truth.

Cache, idempotency map, materializations (Phase 4) and scorecard rewards (Phase 3) must be
rebuildable from <state_dir>/query_log.jsonl plus <state_dir>/results/<query_id>.arrow.

One JSON object per line, one line per engine.run() call (including rejected/killed/error).
Writes are serialized with a lock and flushed per line. Readers must ignore unknown keys.
"""

from __future__ import annotations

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
        ("snapshot_ids", pa.string()),  # JSON object table -> snapshot id
        ("outcome", pa.string()),  # executed|cache_hit|deduped|rejected|killed|error
        ("error_code", pa.string()),  # UkaiError.code or null
        ("est_scan_rows", pa.int64()),  # null if no estimate was made (cache hit, reject pre-plan)
        ("est_bytes", pa.int64()),
        ("actual_scan_rows", pa.int64()),  # null unless outcome == executed
        ("rows_returned", pa.int64()),
        ("duration_ms", pa.float64()),
        ("result_ref", pa.string()),  # results/<query_id>.arrow for executed, else null
        ("served_from", pa.string()),  # query_id whose result was served (hit/dedup/replay)
        ("replay_of", pa.string()),  # set when served by idempotency key
        ("scorecard", pa.string()),  # JSON, Phase 3
    ]
)

LOG_FIELDS = tuple(LOG_SCHEMA.names)
