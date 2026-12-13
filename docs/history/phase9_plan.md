# Phase 9 plan: a small metrics (semantic) layer

Written 2026-11-21. User approved about $0.90 of Claude Haiku spend (1 seed). Project total so far is about $3.21 of the $5 cap. No new dependencies: there is no PyYAML in the environment, so definitions are JSON.

Prior art: semantic layers such as dbt MetricFlow, Cube and LookML (metrics compiled from governed definitions); aggregate awareness in BI tools (answer from a pre-aggregated grain); text-to-SQL work showing that a semantic model can improve LLM accuracy. We implement a minimal version and measure it. We don't claim a new technique.

## Question

Cross-question reuse is the project's weakest number: under 1% of reuse crosses task boundaries. Agents write different SQL for the same idea, so exact caching and derivation can't match them. **If agents ask for named metrics and the layer compiles each request to one canonical SQL statement, does reuse go up and scan work go down, without hurting accuracy?**

## Design

1. **Definitions** (`src/ukaidb/bench/metrics.json`, loaded by `engine/metrics.py`). Per table:
   - `metrics`: name → SQL aggregate expression plus a one-line description.
   - `dimensions`: name → SQL expression plus a description. A plain column is also a dimension.
   - Taxi:
     - metrics: trips, revenue (sum total_amount), avg_ticket, avg_fare, avg_tip, total_tip, avg_distance, avg_congestion_surcharge
     - dimensions: pickup_month, pickup_date, pickup_hour, pickup_dow, pu_location_id, do_location_id, payment_type
   - Hits:
     - metrics: hits, users (count distinct userid)
     - dimensions: searchengineid, regionid, os, ismobile, searchphrase, event_date
   - The definitions are ours (trusted). Agents only pick names.
2. **Request:** `metric(table, metrics, by=[], filters=[], order_by=None, desc=True, limit=None)`.
   - `filters` is a list of `{field, op, value}`. `field` is a column or dimension of the table. `op` is one of = <> < <= > >= in between is_null not_null. `value` is a JSON scalar or a list.
3. **Canonical compile.** This is the core idea: aggregate awareness at the request's grain.
   - The SQL for a request depends only on `(table, sorted by, canonically sorted filters)`.
   - It always computes **every metric of the table** at that grain:
     `SELECT <by dims> , <all metrics> FROM t WHERE <filters> GROUP BY <by dims>`, with no ORDER BY or LIMIT.
   - Two requests with the same grain and filters therefore produce byte-identical SQL, whatever metrics they ask for, and the exact cache serves the second. This holds within a task and across tasks.
   - Literals are rendered canonically: numbers with `repr`; strings single-quoted with quotes doubled; booleans TRUE/FALSE; lists sorted.
   - Filter `field`s are validated against the definition and the table's columns. Values are rendered as literals, never pasted in as SQL.
   - The compiled SQL still goes through `engine.run()`, so the safety check, budgets, cache, single-flight and the one-log-row rule all apply unchanged.
4. **Post-processing** happens in Python on the returned Arrow table: project the requested metrics, then sort by `order_by` (a requested metric or dimension, default the first metric, descending) and apply the limit. It's cheap because results are already grouped.
5. **Agent tool** (bench ToolBox only, condition M): `metric`, alongside run_query, get_schema and submit_answer.
   - The tool description lists the metric and dimension names with their one-line descriptions.
   - It returns columns, rows (row cap as for run_query), the compiled SQL, query_id and outcome.
   - Errors are structured as before (`UkaiError`, with a new code `bad_metric_request` for unknown names, bad ops or bad values).
   - The system prompt gets one line: "If a question can be answered from the metric tool's definitions, prefer it; use run_query otherwise."
6. **Condition M** = D (cache + derivation) + the metric tool + that prompt line. The prompt line is a confound, as it was for S. It's needed for the agent to use the tool at all, so it's recorded, not removed.

## Measurement (pre-registered)

- **Command:** `--split` takes one split, so it is two runs: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D,M --seeds 1 --attempts 10 --split open --workers 4 --db data/real.duckdb --out data/runs --max-usd 0.5`, then the same with `--split heldout`. Run `bench estimate` first, and stop if the two estimates total more than $1.
- **Primary:** rows scanned per attempt, M vs D, per split.
- **Secondary:**
  - reuse rate
  - **cross-task reuse**: the share of reused rows whose source query was logged for a different task_id. This is the new report row.
  - attempt accuracy
  - LLM tokens and dollars per attempt
  - **adoption**: the share of attempts that call `metric` at least once, and the share of queries that came from `metric`
- **Decision rule, fixed now:** M "helps" if rows scanned per attempt fall by at least 20% vs D on both splits **and** accuracy is within 2 points of D on both. Otherwise it's a negative or mixed result, recorded as such. With 1 seed there's no variance estimate, and the write-up says so.
- **Before any paid run:** a scripted (SIMULATED) dry run checks that M runs end to end. It costs $0 and isn't a result.

## Acceptance tests (lead writes first: `tests/test_metrics.py`)

- **Compile:**
  - same grain and filters with different metrics give identical SQL
  - filter order and list order don't matter
  - different grains give different SQL
  - unknown metric, dimension or field, a bad op, or SQL-looking text in a value → `bad_metric_request`; the value is rendered as a literal and can't inject
- **Correctness:** on synthetic trips, `metric` results equal a hand-written SQL answer for count/sum/avg by a dimension with a filter, with order_by and limit applied.
- **Reuse:** a second request at the same grain for a different metric is a `cache_hit` in the log, served from the first; a different-filter request executes.
- **ToolBox:**
  - the `metric` tool appears only when enabled
  - its result uses the untrusted envelope and the row cap
  - errors are structured
- **Harness:** condition M exists with derive on, metric tool on, and the prompt line; the report has `cross_task_reuse` and `metric_adoption` rows; a scripted M run completes.
- **Definitions:** every metric and dimension in `metrics.json` compiles and runs on the real tables (marked `real_data`, skipped without data/real.duckdb).

## Out of scope

- An MCP `metric` tool (possible later, as tool 13).
- Joins, derived metrics (ratios of metrics), metric-level time grains beyond the defined dimensions.
- A "narrow" compile ablation (only the requested metrics). That would isolate how much of the effect comes from the wide compile; it costs another paid run, so it's listed, not run.

## Work breakdown

1. Lead: this plan, DECISIONS "Phase 9 contracts", red tests.
2. builder (sonnet): engine/metrics.py, bench/metrics.json, ToolBox `metric`, condition M, report rows.
3. Lead: review (canonical compile, literal rendering, no bypass of run()); scripted dry run; estimate; paid run; results.md; README/WRITEUP.
