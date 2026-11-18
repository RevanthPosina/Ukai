# Results

Every number here has the command that produced it. Label: SIMULATED or REAL.

## Phase 1 (2026-11-17): correctness, not performance

Machine: Apple Silicon Mac laptop, DuckDB 2.0.0, Python 3.12. Data: SIMULATED (`ukaidb.bench.synthetic`).
These are single runs that check behaviour. They are not benchmarks; Phase 2 runs the real workload.

| Check | Command | Result |
| --- | --- | --- |
| Test suite | `uv run pytest -o addopts=""` | 85 passed in 13.93 s; 5 more consecutive runs all green |
| Lint | `uv run ruff check . && uv run ruff format --check .` | clean, 39 files |
| Fresh execution | `ukai run "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city" --json` on `ukai init --synthetic 50000` | executed, est 50000 / actual 50000 scan rows, 15.1 ms |
| Cache hit, new process (cache rebuilt from log) | same command again | cache_hit, 3.0 ms |
| Wall-time kill | `ukai run "SELECT count(*) FROM big a, big b WHERE (a.x+b.x) % 1000003 = -1" --max-wall-ms 500 --json` | exit 2, killed_wall_time at 514 ms; process total 0.86 s; estimate 2,000,000 scan rows for a 1e12-pair join |

Observation: the scan-row estimator is blind to join blow-up (2M estimated rows for 1e12 comparisons). For now the wall-time watchdog is the only defence against this; the estimator needs work in Phase 4.
