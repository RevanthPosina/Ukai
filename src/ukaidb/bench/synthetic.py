"""Deterministic synthetic data (SIMULATED workload data, not real trips)."""

from __future__ import annotations

import random

import pyarrow as pa

CITIES = ["nyc", "sf", "la", "chi", "sea"]


def make_trips(n: int, seed: int = 0, start_id: int = 0) -> pa.Table:
    rng = random.Random(seed)
    return pa.table(
        {
            "id": pa.array(range(start_id, start_id + n), pa.int64()),
            "city": pa.array([CITIES[rng.randrange(5)] for _ in range(n)], pa.string()),
            "fare": pa.array([round(rng.uniform(3, 90), 2) for _ in range(n)], pa.float64()),
            "miles": pa.array([round(rng.uniform(0.1, 30), 2) for _ in range(n)], pa.float64()),
            "day": pa.array([rng.randrange(1, 31) for _ in range(n)], pa.int32()),
        }
    )


def make_big(n: int) -> pa.Table:
    return pa.table({"x": pa.array(range(n), pa.int64())})
