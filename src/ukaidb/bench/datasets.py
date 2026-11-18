"""Real benchmark datasets: NYC TLC yellow taxi (2024-01..03) and ClickBench hits (1M rows).

`prepare()` loads them into a DuckDB file through the engine. Running this module as
`python -m ukaidb.bench.datasets` prepares the data and regenerates ground_truth.json by
executing every reference_sql directly on the database file (bypassing the engine).
"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.engine.api import AgentEngine

BENCH_DIR = Path(__file__).parent
TASKS_PATH = BENCH_DIR / "tasks.json"
GROUND_TRUTH_PATH = BENCH_DIR / "ground_truth.json"
RAW_DIR = Path("data/raw")
TAXI_FILES = [f"taxi/yellow_tripdata_2024-0{m}.parquet" for m in (1, 2, 3)]
HITS_FILE = "hits/hits_0.parquet"

TAXI_RENAMES = {
    "tpep_pickup_datetime": "pickup_at",
    "tpep_dropoff_datetime": "dropoff_at",
    "vendorid": "vendor_id",
    "ratecodeid": "ratecode_id",
    "pulocationid": "pu_location_id",
    "dolocationid": "do_location_id",
}
MAX_ROWS = 10


def _paths(raw_dir: str | Path | None) -> Path:
    return Path(raw_dir) if raw_dir is not None else RAW_DIR


def _rename(names: list[str]) -> list[str]:
    out = [n.lower() for n in names]
    return [TAXI_RENAMES.get(n, n) for n in out]


def load_taxi(raw_dir: str | Path | None = None) -> pa.Table:
    root = _paths(raw_dir)
    tables = []
    for f in TAXI_FILES:
        t = pq.read_table(root / f)
        t = t.rename_columns(_rename(t.column_names))
        tables.append(t)
    # common schema: widest type seen per column (all months agree today; airport_fee is float64)
    fields = []
    for fld in tables[0].schema:
        typ = fld.type
        if fld.name == "airport_fee":
            typ = pa.float64()
        elif pa.types.is_large_string(typ):
            typ = pa.string()
        fields.append(pa.field(fld.name, typ))
    schema = pa.schema(fields)
    aligned = []
    for t in tables:
        t = t.select(schema.names)
        aligned.append(t.cast(schema))
    return pa.concat_tables(aligned)


def _binary_to_utf8(col: pa.ChunkedArray) -> pa.ChunkedArray:
    try:
        return col.cast(pa.string())
    except (pa.ArrowInvalid, pa.ArrowException):
        pass
    chunks = []
    for ch in col.chunks:
        vals = [None if v is None else v.decode("utf-8", errors="replace") for v in ch.to_pylist()]
        chunks.append(pa.array(vals, type=pa.string()))
    return pa.chunked_array(chunks, type=pa.string())


def load_hits(raw_dir: str | Path | None = None) -> pa.Table:
    t = pq.read_table(_paths(raw_dir) / HITS_FILE)
    t = t.rename_columns([n.lower() for n in t.column_names])
    cols = []
    for name, col in zip(t.column_names, t.columns, strict=True):
        typ = col.type
        if pa.types.is_binary(typ) or pa.types.is_large_binary(typ):
            col = _binary_to_utf8(col)
        elif name == "eventdate" and pa.types.is_integer(typ):
            col = col.cast(pa.int32()).cast(pa.date32())  # days since 1970-01-01
        elif name == "eventtime" and pa.types.is_integer(typ):
            col = col.cast(pa.timestamp("s"))  # seconds since epoch
        cols.append(col)
    return pa.table(dict(zip(t.column_names, cols, strict=True)))


def _count(engine: AgentEngine, sess, table: str) -> int | None:
    try:
        res = engine.run(sess, f"SELECT count(*) FROM {table}")
    except Exception:
        return None
    return int(res.table.column(0)[0].as_py())


def _expected_rows(raw_dir: str | Path | None) -> dict[str, int]:
    root = _paths(raw_dir)
    return {
        "taxi": sum(pq.ParquetFile(root / f).metadata.num_rows for f in TAXI_FILES),
        "hits": pq.ParquetFile(root / HITS_FILE).metadata.num_rows,
    }


def prepare(db_path: str = "data/real.duckdb", raw_dir: str | Path | None = None) -> dict:
    """Load taxi and hits into db_path (idempotent). Returns {table: row_count}."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    expected = _expected_rows(raw_dir)
    loaders = {"taxi": load_taxi, "hits": load_hits}
    out: dict[str, int] = {}
    with tempfile.TemporaryDirectory() as state:
        engine = AgentEngine(DuckDBBackend(db_path), state_dir=state, rebuild=False)
        try:
            sess = engine.session("datasets")
            for name, loader in loaders.items():
                have = _count(engine, sess, name)
                if have != expected[name]:
                    engine.load_table(name, loader(raw_dir))
                    have = _count(engine, sess, name)
                out[name] = int(have or 0)
        finally:
            engine.close()
    return out


def data_fingerprint(raw_dir: str | Path | None = None) -> dict:
    """{relative path under data/raw: sha256} parsed from SHA256SUMS."""
    out = {}
    for line in (_paths(raw_dir) / "SHA256SUMS").read_text().splitlines():
        parts = line.split()
        if len(parts) >= 2:
            path = parts[-1].lstrip("*")
            prefix = "data/raw/"
            if path.startswith(prefix):
                path = path[len(prefix) :]
            out[path] = parts[0]
    return dict(sorted(out.items()))


def load_tasks() -> list[dict]:
    return json.loads(TASKS_PATH.read_text())


def json_safe(v: Any) -> Any:
    """Convert a DuckDB cell to a JSON-safe value (dates ISO, Decimal -> float)."""
    if v is None or isinstance(v, bool | int | str):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dt.datetime | dt.date | dt.time):
        return v.isoformat()
    return str(v)


def run_reference(con, task: dict) -> Any:
    """Execute a task's reference_sql on a duckdb connection; scalar or list of row-lists."""
    rows = con.execute(task["reference_sql"]).fetchall()
    safe = [[json_safe(c) for c in r] for r in rows]
    if task["answer"]["kind"] == "scalar":
        if len(safe) != 1 or len(safe[0]) != 1:
            raise ValueError(f"{task['id']}: scalar task must return exactly one cell")
        return safe[0][0]
    return safe


def validate_answer(task: dict, ans: Any) -> str | None:
    """Return a reason the reference result is unusable, else None."""
    if task["answer"]["kind"] == "scalar":
        return "all-NULL" if ans is None else None
    if not ans:
        return "empty"
    if len(ans) > MAX_ROWS:
        return f">{MAX_ROWS} rows"
    if all(c is None for r in ans for c in r):
        return "all-NULL"
    return None


def generate_ground_truth(db_path: str = "data/real.duckdb") -> dict:
    import duckdb

    tasks = load_tasks()
    con = duckdb.connect(db_path, read_only=True)
    answers: dict[str, Any] = {}
    problems = []
    try:
        for t in tasks:
            ans = run_reference(con, t)
            bad = validate_answer(t, ans)
            if bad:
                problems.append(f"{t['id']}: {bad}")
            answers[t["id"]] = ans
        version = duckdb.__version__
    finally:
        con.close()
    if problems:
        raise SystemExit("unusable reference results: " + "; ".join(problems))
    gt = {
        "data_sha256": data_fingerprint(),
        "duckdb_version": version,
        "answers": answers,
    }
    GROUND_TRUTH_PATH.write_text(
        json.dumps(gt, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    )
    return gt


def main() -> None:
    t0 = time.perf_counter()
    counts = prepare()
    print(f"prepared {counts} in {time.perf_counter() - t0:.1f}s")
    gt = generate_ground_truth()
    print(f"wrote {GROUND_TRUTH_PATH} ({len(gt['answers'])} answers)")


if __name__ == "__main__":
    main()
