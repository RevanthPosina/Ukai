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

## Phase 2 harness dry run (2026-11-17): SIMULATED, not evidence

Command: `uv run python -m ukaidb.bench run --agent scripted --condition A,B --seeds 3 --split all --workers 4 --db data/real.duckdb --out data/runs`, then `uv run python -m ukaidb.bench report --run data/runs/20261117-234804-1147`.
Data: REAL (NYC taxi 2024-01..03, 9,554,778 rows; ClickBench hits_0, 1,000,000 rows). Agent: SIMULATED (seeded script that runs the reference SQL plus scripted probes). Wall time 5.5 s.

| metric | A (no reuse) | B (cache + dedup) |
|---|---|---|
| tasks solved | 30 (0) | 30 (0) |
| scan rows (total) | 286,558,229 (42,471,013) | 215,227,260 (4,915,137) |
| scan rows / task | 9,551,941 (1,415,700) | 7,174,242 (163,838) |
| queries / task | 4.111 (0.051) | 4.111 (0.051) |
| duplicate query % | 56.218 (0.298) | 56.218 (0.298) |
| shape-duplicate % | 56.218 (0.298) | 56.218 (0.298) |
| cache hit rate | 0 (0) | 0.562 (0.003) |
| wall time (s) | 0.845 (0.032) | 0.793 (0.232) |
| estimator error median | 2.783 (2.428) | 0.782 (0.006) |
| estimator error p90 | 4,664 (0) | 485.748 (97.205) |

Mean (stdev) over 3 seeds. How to read it:
- The script sets the duplicate rate and the 25% scan reduction by design (it repeats schema probes per task). This proves the harness and the cache work end to end; it says nothing about real agents.
- 30/30 solved only shows that checker and ground truth agree with the reference SQL.
- Real finding about the estimator: p90 error of 4,664x. The scan-node estimate ignores LIMIT early termination (`SELECT * ... LIMIT 5` estimates the full table). A and B estimator rows differ because B executes fewer, mostly non-probe, queries. Fix in Phase 4 (LIMIT-aware estimate, Parquet stats).
- Wall time differences are noise at this scale.

Cost estimate for the real run: `uv run python -m ukaidb.bench estimate --agent claude --seeds 3 --conditions A,B --split all` gives `claude-haiku-5-5 ($0.1/$0.5): 7,488,000 in + 432,000 out tokens = $0.96` (assumes 8 turns/run, no prompt caching).
