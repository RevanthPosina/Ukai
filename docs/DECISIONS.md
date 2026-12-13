# Decisions

One line each: decision, why, date.

## Interface contracts (Phase 0)

- **Backend** (`src/ukaidb/backend/base.py`): `open_session/close_session`, `execute(session_id, sql, params) -> ExecResult(table, actual_scan_rows, duration_ms)`, `explain(sql, pool_id) -> Plan(scan_nodes, est_rows, est_bytes, output_columns)`, `interrupt(session_id)`, `snapshot_id(table, pool_id)`, `tables()`, admin `load_table/append`, pools `create_pool/discard_pool/pool_append/pools`. One cursor per session; interrupt is session-scoped. Engine, agents and bench import only this protocol. 2026-11-17
- **Session** (`src/ukaidb/engine/session.py`): `Session(agent_id, session_id, budget: Budget, role: reader|writer, pool_id)`; `Budget(max_scan_rows, max_wall_ms, max_rows_returned)` per session; `AgentQuota(capacity, refill_per_s)` token bucket per agent in scan rows. Default role reader. 2026-11-17
- **Engine** (`src/ukaidb/engine/api.py`): one `AgentEngine`; the 10-step `run()` pipeline order in its docstring is part of the contract. 2026-11-17

## Decisions

- docs/PLAN.md is the old root Plan.md, moved; brief's "build from scratch" overrides the plan's "split the POC files" and `bench.synthetic` H1-H3 done line (no POC exists). 2026-11-17
- UkaiDB is its own git repo (parent ~/Learning/Projects repo has no commits and unrelated projects). 2026-11-17
- DuckDB 2.0.0, PyArrow 26 pinned by uv.lock; hatchling build backend, src layout. 2026-11-17
- Package/CLI names live only in `ukaidb/_name.py`. 2026-11-17
- "Scan rows" = rows emitted by scan operators after pushed-down filters, for both estimate (EXPLAIN JSON "Estimated Cardinality") and actual (profiling); same unit so estimator error is meaningful. It undercounts work in joins (a cross join of two 1M tables estimates 2M); the wall-time watchdog covers that. 2026-11-17
- Snapshot id = random token per write, persisted in a DuckDB metadata table; a fresh database never collides, so a rebuilt cache can't serve another database's results. Writes made outside the engine are not tracked (documented limit). 2026-11-17
- Fingerprints from DuckDB `json_serialize_sql` AST: drop query_location, lowercase identifiers (not string literals), sort AND/OR children and IN lists, rename table aliases to canonical names only when every alias in the query is unique (else leave as is). Output column aliases are kept, since they change the result schema and can be referenced by ORDER BY. Correctness over hit rate. 2026-11-17
- Shape fingerprint: every constant, param and LIMIT value becomes `?`; IN lists collapse to one `?`. 2026-11-17
- Not cacheable: random/now/current_date/uuid-style functions and USING SAMPLE. 2026-11-17
- Safety: only single SELECT statements (json_serialize_sql rejects others); deny file and table functions except range/generate_series/unnest; deny `pool_*` schemas and `__*` tables; DuckDB `enable_external_access=false` after load. Data is loaded into native DuckDB tables, not read from Parquet, in Phase 1. 2026-11-17
- Cache hits, dedup joins and idempotent replays cost zero budget and skip admission; reuse is the product. 2026-11-17
- Wall-time kill: watchdog interrupts at max_wall_ms, and if the deadline passed by the time execute returns, the outcome is still killed_wall_time. Same deadline either way. 2026-11-17
- Single-flight followers whose leader was rejected/killed retry once on their own budget; SQL errors propagate. 2026-11-17
- Idempotency pins only successful results, and a replay returns the original result even after snapshot changes (retry safety beats freshness). Logged as outcome cache_hit with replay_of set; outcome enum stays as specified. 2026-11-17
- Log = JSONL + Arrow IPC result files under the state dir; simple, append-only, readable by DuckDB later. 2026-11-17
- Pools (Phase 1): DuckDB schema `pool_<id>` with views `T = main.T UNION ALL pool_<id>.__delta_T`; pool sessions set search_path on their own cursor. Phase 5 replaces with Iceberg. 2026-11-17
- No pytest-timeout (new dep); tests bound waits with thread joins. 2026-11-17
- `Backend.explain` takes `params` so parameterized queries get a real estimate and admission. 2026-11-17
- `cache_enabled=False` also disables single-flight dedup, so condition A is plain execution with no reuse. 2026-11-17
- Killed runs debit the agent bucket by their estimate (they consumed work); rejected runs debit nothing. 2026-11-17
- Leaders whose snapshots changed mid-execute share no result; followers retry once. 2026-11-17
- Phase 2 data: NYC TLC yellow taxi 2024-01..03 (~9.5M rows) + ClickBench hits_0 (1M rows), checksums in data/raw/SHA256SUMS; loaded into data/real.duckdb as tables `taxi`, `hits`. 2026-11-17
- `anthropic` SDK added for the agent loop only (user-approved); engine stays SDK-free. 2026-11-17
- Agent default model claude-haiku-5-5 ($0.10/$0.50 per M tokens); hard USD cap via a spend meter, default $5. 2026-11-17
- Condition A = AgentEngine(cache_enabled=False), not a separate plain-DuckDB path, so both conditions log identically and duplicate % is measured the same way; reuse is the only difference. 2026-11-17
- Agents of one seed share one engine and run concurrently, so cross-agent reuse can show up in B. 2026-11-17
- Tool results capped at 50 rows and wrapped as untrusted data, never merged into instructions. 2026-11-17
- A scripted, seeded SIMULATED agent exercises the harness offline; its numbers never count toward the go/no-go. 2026-11-17
- User chose build-only for Phase 2: no paid runs until they supply a key and say go. 2026-11-17
- Local agent via Ollama (stdlib HTTP, no new dep), same system prompt/tools/row cap/max_turns as ClaudeAgent; temperature 0, so seeds only reorder tasks. Results labeled REAL (ollama:<model>) and reported apart from Claude. 2026-11-17
- Phase 2 verdict revised to GO, re-scoped: reuse targets parallel-attempt (fan-out) workloads; pools and cost guardrails become co-equal pillars. Evidence: docs/results.md 10-attempt Haiku run. 2026-11-18
- Derivation cache: rename/subset/LIMIT-prefix/reorder rule, verified offline (+10 pts hit rate, +9% rows saved, 0 wrong). Roll-up and filter subsumption deferred until the replay shows them worth the risk. 2026-11-18
- Filter and roll-up derivation measured at 0 hits on the 10-attempt logs, so they are not built into the engine. Engine derivation = project rule only. Revisit (incl. date-aligned range filters) if a drill-down workload shows them. 2026-11-18

## Phase 3 contracts

- **Scorecard** (`engine/scorecard.py`): engine computes it for every successful `run()` in every condition (so warning rates are measurable in B too), logs it, and sets `QueryResult.scorecard`. Keys exactly: served_from (fresh|cache|dedup), rows_scanned, est_rows, budget_used_pct, result_rows, warnings, cost_rank (low <10% of referenced table rows, medium <50%, high). Never a correctness signal. Whether the agent sees it is a ToolBox flag (`scorecard=True`), which adds `truncated` and the tool-level `truncated_result` warning to its copy only. 2026-11-18
- **Lint codes**: full_scan_large_table (raw rows from a table >= 1M rows: no WHERE, no LIMIT, no aggregate; narrowed after the dry run warned on 82% of queries, mostly legitimate whole-table aggregates), cross_join (CROSS_PRODUCT in the plan), select_star (SELECT * without LIMIT on a table >= 1M rows), repeated_query (same fp_exact earlier in this session), truncated_result (tool-level). 2026-11-18
- **Plan** gains `operators: tuple[str, ...]` (physical operator names) so lint stays backend-agnostic; `est_rows` is capped by LIMIT when only streaming operators (projection, filter, scan) sit between the limit and the scan. 2026-11-18
- Two acceptance tests switched count(*) to sum(): DuckDB answers count(*) from metadata, so no scan runs (builder's finding). 2026-11-18
- Phase 3 result: scorecard steering showed no benefit on held-out (accuracy 95 vs 94, more queries and scans). The scorecard stays as logged observability, not a claimed agent-efficiency feature. 2026-11-18
- `cross_join` lint must only fire when both inputs of a CROSS_PRODUCT are estimated above 1 row (held-out showed 27/27 false positives from single-row aggregate combinations). Fix before any further agent runs; any re-evaluation of steering needs a fresh task set, not the held-out split. 2026-11-18

## Phase 4 contracts

- Phase 4 scope (PLAN.md "borrowed OLAP techniques"): (a) derivation cache, "project" rule only, as measured by the replay; (b) layout: sorted copy of the large table, measured by re-running logged SQL; (c) multi-query shared scans DROPPED: they need executor changes inside DuckDB, and cross-task sharing measured under 1%. Recycler-style eviction is deferred until a cache ever evicts on our workloads. 2026-11-18
- **Derivation** (`engine/derive.py`): new pipeline step 5b, after an exact cache miss and before single-flight. It looks for a cached entry with the same derivation core (canonical FROM/CTE/WHERE/GROUP BY/HAVING/DISTINCT), the same snapshot ids and the same pool, where the project rule holds (subset of select exprs with renames, compatible ORDER BY/LIMIT). It computes the result through a new `Backend.derive(source: pa.Table, sql: str)`, which runs SQL over the source registered as `cached`, so the engine still never imports duckdb. Outcome "derived", zero cost (skips admission and quota, like a hit), served_from = source query_id, result stored and cached under Q's own key. `AgentEngine(derive_enabled=True)` applies only when cache_enabled. stats() gains "derived"; scorecard served_from gains "derived". 2026-11-18
- Phase 4 outcome: derivation cache KEPT (engine-replay: reuse 56% to 66%, executed scan rows -20%, 0 wrong of 13). Sorted layout DROPPED (-0.7% wall time; data already 0.956 time-correlated). Shared scans DROPPED (needs executor changes; cross-task sharing under 1%). 2026-11-18

## Phase 5 decisions

- Storage for pinned pools: DuckLake (DuckDB extension), user-approved deviation from PLAN.md's Iceberg. DuckLake snapshots/time travel pin each pool's base; branching (delta + tombstones, diff, merge, compare) stays our layer. 2026-11-18
- `mcp` Python SDK added for server/mcp.py only (user-approved); engine stays SDK-free. 2026-11-18

## Phase 5 contracts

- **DuckLakeBackend** (`backend/ducklake.py`, `DuckLakeBackend(root)`) implements the full Backend protocol over a DuckLake catalog at `<root>/meta.ducklake` with Parquet under `<root>/files/`. Per-table snapshot ids stay our tokens; each token also records the DuckLake snapshot version it corresponds to. DuckDBBackend keeps its Phase 1 overlay pools for the existing tests. 2026-11-18
- **Pools v2** (engine API, backend-agnostic):
  - `create_pool(name, parent=None, ttl_s=None)` pins each base table at its current DuckLake version, or at the parent's state; metadata-only.
  - Pool state = pinned base minus tombstones (base rowids) plus a delta.
  - `pool_write` appends; `pool_delete(session, table, where)` and `pool_update(session, table, set, where)` return affected row counts. Predicates and SET expressions pass the safety checker as part of a SELECT.
  - `diff_pool(pool_id, table)` returns `{added, removed}` Arrow tables.
  - `merge_pool(pool_id)` applies all tables in one transaction, bumps snapshot ids, closes the pool, and returns `{"tables": {t: {"added", "removed"}}}`. If any written table's main version moved since pinning, it raises `merge_conflict` (retryable) and applies nothing.
  - `rebase_pool(pool_id)` re-pins to current main and keeps the delta and tombstones.
  - `compare(session, sql, pools)` runs sql per pool (None = "main") through run() and unions the results with a leading `pool` column.
  - `gc()` discards pools past their TTL and returns their ids. 2026-11-18
- **MCP tool layer** (`server/mcp.py`): `UkaiTools(engine, agent_id)` holds one agent's reader session and its pools, with one method per tool: run_query(sql, pool_id=None), estimate_cost(sql, pool_id=None), get_schema(), create_pool(name, parent=None), pool_write(pool_id, table, op=append|delete|update, rows=None, where=None, set=None), diff_pool, merge_pool, discard_pool, compare(sql, pools). Results carrying data use the agents/tools.py untrusted envelope, and errors are structured dicts. An agent may write, merge or discard only pools it created. `build_server(engine)` registers the tools with the `mcp` SDK; `ukai mcp --db <lake root>` serves over stdio. 2026-11-18
- Pools v2 review (2026-11-18):
  - The `ukai` registry schema is denied to every session; the review found main sessions could read `ukai.pools`.
  - Known limits, documented rather than fixed:
    - Merge and rebase of nested pools are not implemented.
    - An in-place update of a main row keeps its rowid and is not seen as a conflict. The engine itself only appends or replaces main tables, which are detected.
    - TTLs are in memory only.
    - Discarded pools' Parquet files stay until DuckLake snapshot expiry runs.
- MCP review (2026-11-18): pools are private to their creating agent for reads too (run_query, estimate_cost, diff_pool, compare), not only writes; the review found other agents could read them.

## Phase 6 decisions

- User approved about $2 (cap $2.50) for 3-seed A/B/D headline runs on open + heldout; project total about $3.2 of $5. 2026-11-18
- License: MIT (user's choice). 2026-11-18

## Phase 7 contracts

- **Event log** (`<state_dir>/events.jsonl`, append-only, flushed per line like the query log, torn trailing lines ignored).
  - Fields: v, ts, event_id, kind, agent_id, pool_id, table, before_token, after_token, parent_pool, pinned_tokens (JSON table -> token), rows, details.
  - Kinds: load_table, append, create_pool, pool_append, pool_delete, pool_update, merge, rebase, discard_pool, gc.
  - Every engine write call appends events with exactly one new event_id. A merge, or a gc that drops several pools, writes one row per table or pool under that shared id. Queries never write events. `AgentEngine.read_events()` returns the rows. 2026-11-18
- **Provenance** (`engine/provenance.py`, pure Python, rebuilt from query_log.jsonl + events.jsonl).
  - `AgentEngine.provenance()` returns an object with:
    - `lineage(qid)` -> {source, chain, snapshots, events}
    - `impact(event_id)` -> {stale, pinned, by_agent}
    - `why_invalidated(qid)` -> [event_id]
    - `export(dir)` -> {"nodes": path, "edges": path}
    - `node_set()` / `edge_set()`, for equality checks
  - Edge kinds: served_from, read, by, for, in, next (labelled event_id), pinned_at, child_of, merged.
  - Export schema:
    - edges(src, dst, kind, event_id)
    - nodes(id, kind, pool_id, agent_id, task_id, ts)
  - Query-level provenance only, not tuple-level. 2026-11-18

## Phase 8 contracts

- **8A. Row-level merge conflicts** (adapted from PG19 logical-replication conflict detection). 2026-11-20
  - Row identity is the DuckLake rowid. It is stable under in-place UPDATE (checked 2026-11-20). An engine merge rewrites updated rows as delete + insert, so they get new rowids.
  - Tombstones record the op: `__tomb_<t>(layer, rid, op)` with op in {delete, update}. A tombstone table without `op` (older lakes) reads as delete.
  - **Check.** Both `merge_pool` and `rebase_pool` run a row-level check on every layer-0 tombstone. They compare the row at the pool's pinned base version (time travel) with current main, using `hash` of all user columns:

    | Current main | Pool op | Type |
    |---|---|---|
    | identical | any | no conflict |
    | rowid present, content differs | any | `update_differs` |
    | rowid gone | update | `update_deleted` |
    | rowid gone | delete | `delete_missing` |
    | table replaced since pinning (generation changed) | any | `table_replaced` |

    - Merge also keeps its table-level check: a written table whose engine token moved still raises `merge_conflict` and needs a rebase.
    - The row-level check is what catches writers outside the engine, which don't move tokens.
  - **Policy.** `on_conflict` is "abort" (the default) or "skip_delete_missing" on merge_pool, rebase_pool and check_pool.
    - The skip policy drops the affected tombstones. Every other type always aborts.
    - Abort is the default, unlike PG's skip, for two reasons. An agent's cleanup count would otherwise change silently. And a row updated by another pool's merge looks deleted (new rowid), so `delete_missing` can hide an update-versus-delete conflict.
  - **Report.**
    - `MergeConflict(message, report)`: `report = {"moved_tables": [...], "conflicts": {type: n}, "rows": [{"table", "rid", "type", "pool_op"}] (at most 20)}`.
    - `UkaiError` gains an optional `details: dict | None`, set to the report for `merge_conflict`. `to_dict()` includes it.
  - **check_pool.** `AgentEngine.check_pool(pool_id, on_conflict="abort")` returns `{"mergeable": bool, "rebase_ok": bool, **report}` and changes nothing:
    - `rebase_ok`: no row conflicts left after the policy.
    - `mergeable`: `rebase_ok` and no moved tables.
  - **Events.** A failed merge or rebase writes no event. A successful one under the skip policy puts `{"skipped": {"delete_missing": n}}` in each affected table's event `details`.
  - **MCP.** New tools `rebase_pool(pool_id, on_conflict="abort")` and `check_pool(pool_id, on_conflict="abort")`. `merge_pool` gains `on_conflict`. All three are owner-only. The review found the merge_conflict hint told agents to call `rebase_pool`, which MCP didn't expose.
- **8B. explain** (adapted from PG19's EXPLAIN Memoize estimates). 2026-11-20
  - `AgentEngine.explain(session, sql, params=None) -> dict` returns:
    - `safety`: "ok", or the error code
    - `fp_exact`, `fp_shape`, `snapshot_ids`
    - `would_serve`: cache_hit | derived | inflight | execute
    - `source_query_id`: the query whose result would be reused; None for execute
    - `est_scan_rows`, `scan_nodes`
    - `admission`: "admit", or the error code
    - `warnings`: lint codes, excluding repeated_query
  - Explain never raises for safety, budget or quota reasons; it reports them. It does raise UkaiError for unknown_pool.
  - Side effects: none. No query-log row, no cache access that changes LRU or hit stats, no single-flight registration, no quota debit, no repeated_query state.
  - `estimate()` keeps its keys.
  - Interfaces: CLI `ukai explain SQL [--json]`; MCP tool `explain_query(sql, pool_id=None)`. The MCP tool returns `source_query_id` only for the caller's own queries, else `"another agent's result"`.
- **8C. stats** (adapted from pg_stat_statements). 2026-11-20
  - `AgentEngine.query_stats(by="shape"|"agent"|"task", since=None) -> list[dict]` (named so as not to clash with the existing `stats()` counters) is computed from the query log only, sorted by calls descending.
  - Row keys: key, calls, executed, cache_hit, derived, deduped, replay, rejected, killed, error, agents, rows_scanned, rows_saved, p50_ms, p95_ms, example_sql.
  - Definitions:
    - `replay` counts rows with replay_of set; those rows are not also counted under their outcome.
    - `rows_scanned` sums actual_scan_rows.
    - `rows_saved` sums, over reused rows (cache_hit, derived, deduped, replay), the actual_scan_rows of the executed query found by following served_from/replay_of to the root.
  - CLI: `ukai stats [--by ...] [--top N] [--json]`.
- **MCP: `estimate_cost` folded into `explain_query`** (2026-11-21, user approved). `explain_query` returns a superset of what `estimate_cost` did: `would_serve == "cache_hit"` replaces `cached`, and `admission == "admit"` replaces `would_admit`. Two near-identical tools could make an agent pick the wrong one, and removing it saves 262 characters of tool list per request. The MCP server now has 12 tools. `AgentEngine.estimate()` is unchanged. The live demo task now also asks for `check_pool` and `rebase_pool`, which the Phase 8A tool additions had left out of it.

## Phase 9 contracts

- **Metrics layer** (`engine/metrics.py`, pure Python + pyarrow; no duckdb import). 2026-11-21
  - **Definitions.** `MetricDefs(spec: dict)` and `MetricDefs.load(path)`.
    - The spec is `{table: {"metrics": {name: {"sql", "description"}}, "dimensions": {name: {"sql", "description"}}}}`.
    - Real definitions live in `src/ukaidb/bench/metrics.json` (JSON because there is no PyYAML).
    - Signatures: `MetricDefs(spec, columns: dict[str, list[str]] | None = None)` and `MetricDefs.load(path, engine=None)`. With an engine, columns come from the engine's schema; the bench toolbox supplies them the same way.
    - Accessors: `tables()`, `metric_names(table)`, `dimension_names(table)`, all in definition order.
  - **Compile.** `defs.compile(table, metrics, by=(), filters=()) -> Compiled(sql, by, metrics)`.
    - The SQL depends only on `(table, sorted by, canonical filters)`. It always selects every metric of the table, aliased by name, in definition order, after the by-dimensions in sorted order, aliased by name.
    - There is a WHERE clause only when filters exist, a GROUP BY only when by is non-empty, and no ORDER BY or LIMIT.
    - **Filters** are dicts `{field, op, value}`:
      - field: a dimension name (its SQL is used) or a table column, checked against a column list given to MetricDefs or the engine schema
      - op in `=, <>, <, <=, >, >=, in, between, is_null, not_null`
      - value: a JSON scalar (number, string, bool) or a list for in/between; null is allowed only with is_null/not_null
    - Canonical order sorts filters by `(field, op, rendered value)`. Literals: ints/floats via `repr`; strings single-quoted with `'` doubled; bools TRUE/FALSE; `in` lists rendered sorted and de-duplicated.
    - Any violation raises `UkaiError("bad_metric_request", ...)` with a hint naming the valid names.
  - **Query.** `metric_query(engine, session, defs, table, metrics, by=None, filters=None, order_by=None, desc=True, limit=None) -> MetricResult(table, sql, result)`.
    - `result` is the `QueryResult` from `engine.run(session, sql)`, so caching, safety, budgets and logging are unchanged.
    - `table` is the projection to `by + metrics` (in the request's order), sorted by `order_by` (default: the first requested metric), descending unless `desc=False`, then limited. Ties break by the by-columns ascending.
  - Error code `bad_metric_request` (not retryable).
- **ToolBox** (`agents/tools.py`). `ToolBox(..., metrics: MetricDefs | None = None)`.
  - `tool_defs()` returns TOOLS plus a `metric` tool when metrics is set. Its description lists each table's metric and dimension names with descriptions.
  - `metric(**args)` returns the untrusted envelope with `{columns, rows, row_count, truncated, outcome, query_id, sql}` and uses the row cap. Errors are structured like run_query's.
  - Metric calls count as queries for the toolbox's query counter.
  - The agents (claude, ollama) send `toolbox.tool_defs()` instead of the TOOLS constant.
- **Condition M** (`bench/harness.py`).
  - `ConditionSpec.metrics: bool = False`.
  - `CONDITIONS["M"] = ConditionSpec(cache=True, scorecard=False, system_extra=METRIC_PROMPT_LINE, derive=True, metrics=True)`.
  - `METRIC_PROMPT_LINE` (in agents/claude_agent.py) = "If a question can be answered from the metric tool's definitions, prefer it; use run_query otherwise."
  - `run_benchmark(..., metric_defs: MetricDefs | None = None)` defaults to loading bench/metrics.json.
  - Per-seed report rows:
    - `cross_task_reuse_pct`: of the rows served by reuse (cache_hit, derived, deduped), the % whose served_from row has a different task_id
    - `metric_adoption_pct`: % of attempts with at least one metric call
    - `metric_query_pct`: % of logged queries issued through `metric`. The toolbox records the query_ids of its metric calls, and the harness writes them to `<seed_dir>/metric_queries.json`. The query log schema is unchanged.
- **Phase 9 verdict** (2026-11-21): condition M fails the pre-registered rule, with rows scanned +2.0% (open) and +5.6% (held-out) versus D, and held-out accuracy -5 points. It is recorded as a negative result in results.md. The metric tool and condition M stay in the code for reproduction. They are not on by default anywhere, and the MCP server doesn't expose them.

## Phase 10 contracts

Plan: `docs/phase10_plan.md`. Acceptance tests: `tests/test_commerce.py`, `tests/test_guards.py`, `tests/test_phase10_harness.py`. 2026-12-12.

- **General principle for guards: when unsure, stay silent.** A false alarm costs agent tokens and trust. A missed trap only costs recall, which we measure.
- **Commerce data** (`bench/commerce.py`; uses only pyarrow and the Backend protocol, no new dependencies).
  - **Generate.** `generate(seed: int = 42, n_orders: int | None = 2000, base: str | Path | None = None) -> dict[str, pa.Table]`.
    - `n_orders` is the exact orders row count. With a Contoso base, `None` keeps every base order (the real-data run); without a base, `None` is a ValueError.
    - `base=None` builds a synthetic base. A path points at the extracted Contoso V2 Parquet folder, mapped onto the same shapes.
    - The result is deterministic for a given (seed, n_orders, base).
  - **Tables and columns** (exact names; the overlay owns them):
    - `orders`: order_key, customer_key, store_key, order_ts (TIMESTAMP, UTC), status (placed|shipped|cancelled), currency_code, shipping_fee (local currency). PK order_key.
    - `order_lines`: order_key, line_number, product_key, quantity, unit_price, gross_amount, net_amount, amount (deprecated; not equal to net_amount). Local currency. PK (order_key, line_number).
    - `refunds`: refund_key, order_key, line_number, refund_amount (local), refund_ts. PK refund_key. A line may have more than one refund.
    - `currency_rates`: currency_code, rate_date (DATE), rate_to_usd. PK (currency_code, rate_date). There is a rate for every currency on every calendar day from 2023-06-30 to 2025-07-01 inclusive; USD is 1.0. The governed conversion date is the **UTC date of order_ts**, for refunds too, and the catalog's definitions say so.
    - `customers`: customer_key, name, country. PK customer_key.
    - `customer_history`: customer_key, segment, valid_from (TIMESTAMP), valid_to (TIMESTAMP, NULL = current). PK (customer_key, valid_from). A customer's intervals don't overlap, and together they cover all of that customer's order_ts.
    - `stores`: store_key, country, tz (IANA name). PK store_key.
    - `products`: product_key, category, brand. PK product_key.
    - `fiscal_calendar`: cal_date (DATE), fiscal_year, fiscal_quarter, fiscal_month. FY starts 1 July and is named by its end year, so FY2025 = 2024-07-01..2025-06-30.
  - order_ts lies in [2023-07-01, 2025-07-01) UTC. For Contoso, dates are **not** remapped: orders are filtered to this window and keep their real dates. Only the time of day is synthesized, because Contoso's `DT` is always midnight.
- **Contoso base mapping** (2026-12-12; data: `parquet-100k.7z`, sha256 `ded28dd7d3de15aee2bcaa1c0153d73929ddb7c1a25d0692f15283e171f63af5`, extracted to `data/raw/contoso/parquet/`). Facts checked by the lead:
  - Contoso prices are in USD.
  - `currencyexchange` (Date, FromCurrency, ToCurrency, Exchange) is daily from 2016 to 2026 for USD, EUR, CAD, GBP and AUD.
  - `sales.ExchangeRate` equals `currencyexchange(USD→CurrencyCode)` on the order date.
  - Orders run from 2016-05 to 2025-12, about 33k of them inside our window.
  - Store countries are AU, CA, DE, FR, GB, IT, NL, US, plus `--`/Online.
- **The mapping:**
  - `orders` comes from orders.parquet: OrderKey→order_key, CustomerKey, StoreKey, CurrencyCode, and the DT date plus a synthesized time.
  - `order_lines` comes from orderrows.parquet: RowNumber→line_number, ProductKey, Quantity. Local amounts use the rate r = USD→local on the order date: unit_price = UnitPrice·r, gross_amount = Quantity·UnitPrice·r, net_amount = Quantity·NetPrice·r.
  - `currency_rates` comes from currencyexchange (c→USD) for every day 2023-06-30..2025-07-01.
  - `customers`: customer_key, name = GivenName + ' ' + Surname, country = Country.
  - `products`: product_key, category = CategoryName, brand = Brand.
  - `stores`: store_key, country = CountryName, tz from a fixed country map (Online → UTC).
  - status, shipping_fee, amount, refunds, customer_history and fiscal_calendar come from the seeded overlay, as for the synthetic base.
  - `n_orders` with a base keeps the first n orders by order_key inside the window; `None` keeps all of them.
- **Shared vocabulary:** the synthetic base uses Contoso's category names, the same 5 currencies and Contoso's store country names, so every task is valid and live on both bases.
- **Prepare and truth:**
  - `python -m ukaidb.bench.commerce --base data/raw/contoso/parquet --db data/commerce.duckdb` calls `prepare(db_path, base, seed=42, n_orders=None, truth_path=TRUTH_PATH)`.
  - That loads the tables through the engine and writes `bench/commerce_truth.json` as `{"data_hash", "seed", "answers": {task_id: truth}}`.
  - `data_hash` is the sha256 over the sorted base parquet files' bytes plus the seed. It is exposed as `data_hash(base, seed)`; for the synthetic base it hashes the generator parameters. Module constant `TRUTH_PATH` = bench/commerce_truth.json.
  - `checker._ground_truth()` merges the answers from `ground_truth.json` and `commerce_truth.json`, when the latter exists, so the bench's default check grades commerce tasks.
  - No order_ts falls within 14 hours of a UTC calendar-month boundary. That way month, quarter and year windows are the same in UTC and in store-local time, and only day-level (T7) questions depend on the timezone. This is a measurement design choice that isolates T7, recorded here as one.
  - Trap isolation: only T2 tasks need refunds; the other trap tasks ask for figures before refunds (for example, net sales). Required filters (T1) and currency conversion (T4) are background requirements of every money task, and both have guards.
  - At least 3 currencies, including USD. Cancelled share is 4-15%. Every refund_amount is > 0, and a line's total refunds are ≤ its net_amount.
  - Module constants `TASKS_PATH` (bench/commerce_tasks.json) and `CATALOG_PATH` (bench/commerce_catalog.json).
  - `load(engine, tables)` loads every table through `engine.load_table`. `INDEPENDENT: dict[task_id, Callable[[dict[str, pa.Table]], Any]]` recomputes one task per trap without SQL.
- **Tasks** (`bench/commerce_tasks.json`).
  - Each task has the usual fields (`id, split, dataset="commerce", question, reference_sql, answer`) plus:
    - `trap`: one of T1-T8, or `"none"`
    - `naive_sql`: str, or null for controls
    - `expected_check`: a check name, or null
  - 24 trap tasks (3 per trap) and 8 controls. Dev = 1 per trap + 2 controls; held-out = the rest.
  - `expected_check`: T1 required_filter; T2, T3, T5 fanout; T4 currency_mix; T8 deprecated_column; T6, T7 null.
  - Questions use business wording: no snake_case identifiers, and no per-trap giveaway words (see the tests).
- **Catalog** (`bench/commerce_catalog.json`, loaded by `engine/guards.py`). It is a JSON object with these keys:
  - `version` (1), `reporting_timezone`, `fiscal_year_start_month` (7)
  - `definitions`: name → prose; it must include `net_revenue`
  - `tables`: name → `{description, grain, primary_key: [col], columns: {col: description}}`
  - `scd`: table → `{key: [col], valid_from, valid_to}`
  - `required_filters`: a list of `{column: "table.col", measures: ["table.col"], description}`
  - `money`: `{columns: ["table.col"], currency_column: "table.col", rates_table}`
  - `deprecated`: `"table.col"` → `"table.col"` (the replacement)
- **Guards** (`engine/guards.py`).
  - `Catalog.from_dict(d)` and `Catalog.load(path)`.
  - `catalog.hash`: the first 16 hex characters of sha256 over the canonical JSON (sorted keys, no whitespace).
  - `catalog.describe() -> str`: deterministic prose covering every table, column description, definition, required filter, money rule and deprecation.
  - `check_sql(sql, catalog) -> list[Check]`. It never raises: unparseable SQL gives `[]`. Output is in a stable order (check name, then message).
  - `Check(check, severity="warn", message, hint, evidence: dict)` is a frozen dataclass with `to_dict()`.
  - It uses DuckDB's parser only through `engine/fingerprint.py`, the existing `json_serialize_sql` path. Columns are resolved through aliases; an unqualified column is resolved only when exactly one table in scope owns it, otherwise it is ignored.
  - Checks (aggregates here means SUM, AVG, and COUNT(col) without DISTINCT, anywhere in the query including subqueries and CTEs):
    - `required_filter`: an aggregate reads one of a rule's `measures`, and no predicate anywhere in the query (WHERE, ON, HAVING, any depth) references the rule's `column`.
    - `currency_mix`: SUM or AVG over a `money` column, unless the query references `rates_table`, or has an equality or IN predicate on `currency_column`.
    - `deprecated_column`: any reference to a deprecated column. The hint names the replacement.
    - `fanout`, defined per SELECT scope:
      - A relation R in the scope is **preserved** when every other relation in the scope is reachable from R through many-to-one edges. An edge R→B is many-to-one when equality predicates (in ON or WHERE) of the form `B.col = <expression over other relations>` cover B's primary key.
      - The check fires on an aggregate when **no** relation whose columns appear in its argument is preserved. For example, `sum(l.net_amount * r.rate_to_usd)` over lines→orders→rates is silent, because lines is preserved.
      - An SCD table counts as covered when its `key` is equality-joined and the join or WHERE predicates reference both `valid_from` and `valid_to`.
      - A derived table or CTE with GROUP BY has the GROUP BY columns as its key.
      - A plain single-table derived relation inherits its base table's PK if it projects all of it (or `*`).
      - Any other derived relation has an unknown key, and the check stays silent.
      - A scope with a single relation never fires.
- **Engine.**
  - `AgentEngine(..., guards: Catalog | None = None)`; `engine.guards` is settable, like `derive_enabled`.
  - With guards on, `run()` sets `QueryResult.checks` to a list of dicts (empty when clean) and `QueryResult.extra["guard_ms"]`. The log row gets `checks` (a JSON string, as with scorecard) and `guard_ms`.
  - With guards off, `QueryResult.checks` is None and the log row has `checks=None`.
  - The engine calls the checks as the module attribute `guards.check_sql(sql, catalog)`, so tests can inject a failure.
  - Checks are computed on every outcome (executed, cache_hit, deduped, derived). They never change rows, the outcome or cache keys. Still exactly one log row per `run()`. An exception inside the guards logs `checks="[]"` and never fails the query.
- **Docs mode** (2026-12-12, lean-docs addendum in phase10_plan.md):
  - The catalog JSON may set `docs_mode`: `"full"` (the default) or `"lean"`.
  - In lean mode `describe()` prints only the header, reporting timezone, fiscal year start, definitions, and tables (description, grain, primary key, columns). It omits the history, required-filter, money and deprecation sections.
  - `docs_mode` doesn't affect `check_sql`. It is part of the canonical JSON, so it changes `hash`.
  - `bench/commerce_catalog_lean.json` has the same `tables` keys, primary keys, grains, `scd`, `required_filters`, `money` and `deprecated` as `commerce_catalog.json`.
- **ToolBox.**
  - `ToolBox(..., catalog: Catalog | None = None)`. When catalog is set, `schema()` adds `"catalog": catalog.describe()`.
  - `run_query` output gets a `"checks"` list only when the engine has guards on; otherwise the key is absent, so D's output is unchanged.
  - `receipt() -> {query_ids: [in order], snapshots: {qid: snapshot_ids}, catalog_hash: str | None, checks: [{query_id, check}]}`.
- **Harness.**
  - `ConditionSpec.guards: bool = False`. `CONDITIONS["G"]` = D + `guards=True` (no prompt change).
  - `run_benchmark(..., catalog: Catalog | None = None)`:
    - every condition's ToolBox gets the catalog
    - guards conditions get `engine.guards = catalog`
    - a guards condition without a catalog → ValueError
    - meta gets `guards: {cond: bool}` and `catalog_hash`
    - with a catalog, `TaskRecord.receipt` (default None) holds `toolbox.receipt()`
- **Report.** These per-seed rows are None when no task has a `trap` field:
  - `trap_accuracy_pct` and `control_accuracy_pct` (attempt-level)
  - `trap_accuracy_by_trap` ({trap: pct})
  - `guard_false_alarm_pct`: % of correct attempts with at least one non-empty `checks` on their log rows, joined by agent_id
  - `guard_flagged_wrong_pct`: % of wrong attempts with at least one non-empty `checks`
  - `guard_ms_median`
  - The guard rows are None when no log row has non-null `checks` (guards off), whether or not tasks have a `trap` field. Each rate is None when its denominator is 0.
- **As built, accepted at review** (2026-12-12):
  - `Check` field order is `(check, message, hint, evidence, severity="warn")`, and `to_dict()` returns the contract's keys.
  - `engine/log.py` LOG_SCHEMA gains `checks` and `guard_ms`; older JSONL logs read fine.
  - `required_filter` counts a column in CASE WHEN or an aggregate FILTER as a predicate, and an unresolved column that matches by name counts as satisfied (stay silent).
  - `fanout` skips any scope with an unknown key or an ASOF, NATURAL, POSITIONAL or LATERAL join.
  - Guards keep a per-catalog memo by SQL string, capped at 4,096 entries. The cold median `guard_ms` is 0.9 ms on the commerce SQL.
  - Lead probe: correct USING, comma-join, NOT IN, filtered-CTE and EXISTS variants are silent; a fan-out join and a missing status filter fire.
  - The plan's query-level precision proxy is replaced by these two attempt-level rates. Answer→query attribution isn't recorded, so query-level precision can't be computed honestly.


## Phase 11 contracts (semantic layer and auditable answers, 2026-12-12)

Plan: `docs/phase11_plan.md`. Tests: `tests/test_semantic.py`.

- **Model** (`bench/commerce_semantic.json`): `name`, `version`, `description`, `bases`, `dimensions`, `metrics`.
  - `bases.order` and `bases.line`: each has `sql`, `key` and `description`. The line base has `parent: "order"`, and its SQL refers to the CTE `order_base`.
  - Each dimension: `base`, `expr` (over that base's columns), `type` (`date`, `int` or `string`), `description`.
  - Each metric: `base`, `agg` (`sum`, `avg` or `count`), `expr` (`*` allowed only for `count`), optional `filter` (a predicate over base columns), `description`.
  - The model is trusted (lead-written and reviewed). Request values are not.
- **`engine/semantic.py`:**
  - `SemanticModel.from_dict` and `.load(path)` validate the model. `.hash` is 16 hex chars of sha256 over the canonical JSON. `.describe()` gives agent-facing text listing every metric and dimension with its description and grain, and the grain rules.
  - **Request:** `{"metrics": [...], "group_by": [...], "filters": [{"dimension", "op", "value"}], "order_by": [...], "limit": int}`. Only `metrics` is required.
    - Ops: `=`, `<>`, `<`, `<=`, `>`, `>=`, `in` (a non-empty list) and `between` (a list of exactly 2, inclusive).
    - Values are checked against the dimension's type: `date` takes an ISO `YYYY-MM-DD` string, `int` an int (not a bool), `string` a str. They are rendered as SQL literals, with strings quoted and `'` doubled, so a value can never inject SQL.
    - `order_by` names must be in the output. The default order is the group_by columns, ascending. `limit` must be a positive int.
  - **`compile(model, request) -> Compiled(sql, grain, notes)`** is pure and deterministic.
    - The SQL is `WITH order_base AS (...), line_base AS (...) SELECT <dims AS name>, <agg(expr) FILTER (WHERE filter) AS name> FROM <grain>_base WHERE ... [GROUP BY ...] ORDER BY ... [LIMIT n]`. The output columns are the group_by dimensions in request order, then the metrics in request order.
    - Mixed metric grains raise an error, as does an order-grain metric grouped by a line-grain dimension.
    - Filters on line-grain dimensions with an order-grain metric compile to `order_key IN (SELECT order_key FROM line_base WHERE <all such filters>)`, and add a note: "Filter on <dims> applied as: orders with at least one line where ...".
    - Errors are `UkaiError("bad_semantic_request", message, hint=...)` (a new code, not retryable). A bad request never reaches the engine or its log.
  - **`query(engine, session, model, request, task_id=None) -> SemanticResult(table, result, sql, receipt)`** runs the compiled SQL with `engine.run(session, sql, task_id=..., annotation={"kind": "semantic", "model": name, "model_hash", "request": <normalized request>})`. That is exactly one log row per call.
  - **Receipt:** `query_id`, `model_hash`, `request`, `metrics` (name, description), `dimensions` (name, description; group_by first, then dimensions used only in filters), `filters_text` (one human-readable line per filter), `notes`, `sql`, `snapshot_ids`, `outcome`, `row_count`.
  - **`explain_answer(model, log_row, provenance=None) -> str`:** plain-language text built from a query-log row. It includes the metric and dimension descriptions, the filters in words, the notes, when it ran, the outcome and rows, and the snapshot ids.
    - It recompiles the logged request. If the SQL matches the logged SQL it says "Verified: the SQL matches model <hash>"; if not, it says the model has changed since. If the log row has no semantic annotation, it raises `UkaiError("bad_semantic_request", ...)`.
    - When a `Provenance` is given and `why_invalidated(query_id)` is non-empty, it says the answer is stale and names the events.
- **Engine:**
  - `run(..., annotation: dict | None = None)`: the dict is stored as JSON in a new `LOG_SCHEMA` column `annotation` (string, null when not given). Nothing else changes: cache, idempotency, guards and safety behave as before.
  - A cache hit still writes its own row, with its own annotation.
- **ToolBox** (`semantic: SemanticModel | None = None`):
  - When it is set, `tool_defs()` adds `query_metrics` (arguments as in the request) and `explain_answer` (`query_id`), and `schema()` adds `"semantic_model": model.describe()`.
  - The `query_metrics` output is the usual payload plus `query_id`, `sql` and `receipt`. It never carries guard `checks`, because the SQL is governed.
  - `explain_answer` accepts only this toolbox's own query ids. Any other id is refused like an unknown one.
  - Successful `query_metrics` calls count in `queries`, go into `receipt()["query_ids"]`, and their ids are also kept in `semantic_query_ids`.
- **Harness:**
  - `ConditionSpec.semantic: bool`. `CONDITIONS["L"]` = D plus guards plus semantic.
  - `run_benchmark(semantic=SemanticModel | None)` raises a `ValueError` mentioning "semantic" if a selected condition needs it and it is missing.
  - The meta gains `semantic` (per condition) and `semantic_hash`.
  - Report rows: `semantic_adoption_pct` (attempts with at least one successful `query_metrics` call) and `semantic_only_pct` (attempts that used `query_metrics` and no `run_query`).
  - The bench CLI gets `--semantic PATH`.
- **CLI:** `ukai explain-answer QUERY_ID --state DIR --model PATH` (the same `--state` convention as the other subcommands) prints `explain_answer` for that log row and exits with 1 on an unknown id or a non-semantic row.


## Phase 12 contracts (2026-12-12)

Plan: `docs/phase12_plan.md`. Tests: `tests/test_bind_errors.py`, `tests/test_fixture_replay.py`.

- **12A: binding errors an agent can fix** (new module `engine/sqlerrors.py`, used by `engine/api.py`; no duckdb import, text and the Backend protocol only):
  - Every `sql_error` raised by `run()` from the parse, EXPLAIN or execute stage gets `details = {"kind", "name", "suggestions", "columns"}`.
    - `kind` is one of `unknown_column`, `unknown_table`, `ambiguous_column`, `type_error`, `syntax` or `other`.
    - `name` is the offending identifier (null when there is none).
    - `suggestions` is at most 5 existing names, closest first (difflib over every table name for `unknown_table`, and over every column of every table for `unknown_column`), each written as `table.column` for columns.
    - `columns` maps each existing table named in the SQL (word match, case-insensitive) to its column list.
  - The `hint` is specific: it names the closest suggestions. For `ambiguous_column` it names the qualified alternatives, and for `syntax` it gives the position text if the backend gave one.
  - When the engine has a governed catalog (`engine.guards`), a suggested column that the catalog marks as deprecated appears in the hint as `table.col (deprecated; use <replacement>)`, so a hint never steers an agent to a known trap without saying so. Added after review; the T8 trap column `amount` is the closest name to a misspelled `amount_usd`.
  - The parser error "unterminated quoted identifier" is classified as `syntax`. When the SQL ends with an unmatched `"`, the hint says to remove the stray trailing double quote. This was added after the transcript analysis showed it was the most common agent SQL error (27 of 39).
  - The `message` never contains the engine's internal `EXPLAIN (FORMAT JSON)` wrapper.
  - The error code stays `sql_error` (retryable). There is still one log row, with `outcome` `error` and `error_code` `sql_error`.
  - A failed bind debits neither the agent's quota nor the session budget.
  - `ToolBox.run_query` returns the error with its `details` (via `UkaiError.to_dict()`).
- **12B: fixture replay** (new module `bench/fixture_replay.py`; `bench/legacy/replay.py` is the earlier derivation study):
  - `FIXTURE_SEEDS = (1, 2, 3, 4, 5)` and `FIXTURE_ORDERS = 2000`. `fixture_tables(seed)` returns `commerce.generate(seed=seed, n_orders=FIXTURE_ORDERS)`, and `fixture_engines()` returns one isolated in-memory `AgentEngine` per seed, loaded with `commerce.load` and cached per process.
  - `replay(task, sql) -> list[CheckResult | None]`: for each fixture, the result of running `sql` is turned into an answer in the same shape the checker expects (the scalar for scalar tasks, otherwise rows). It is graded with `checker.check(task, answer, truth=<reference_sql answer on the same fixture>)`. `None` means the SQL failed on that fixture.
  - `grade(task, sql, real_passed) -> str`:
    - `wrong` if not `real_passed`
    - otherwise `unreplayable` if `sql` is missing or failed on any fixture
    - otherwise `lucky` if any fixture check failed
    - otherwise `correct`
  - `final_sql(transcript_row) -> str | None`: from an autopsy transcript row (as written by `harness.transcript_row`), the SQL behind the submitted answer. That is the SQL of the last successful data call before the last `submit_answer`: a `run_query` call's `sql` argument, or the `sql` field of a successful `query_metrics` result. A tool result is successful when its JSON body has `status` `ok`.
  - **Correction (2026-12-12, after the first re-grade):** "the last successful data call" isn't the source of the answer. Agents often finish with a diagnostic query, or submit some of the columns of a wider result. With that rule, even the semantic-layer run graded 44/66 "lucky". New rule:
    - **`answer_source(task, transcript_row) -> (sql, cols) | None`** checks the successful data calls before the last `submit_answer`, latest first. Calls whose result is `truncated` are skipped.
    - A call is the source if some ordered selection of its columns (`cols`: indices, length = the answer's width: 1 for scalar tasks, otherwise the submitted rows' width), applied to its result `rows`, passes `checker.check(task, projected, truth=<submitted answer>)`. A scalar is taken from a 1-row projection.
    - The first such call wins. `None` means no source was found.
    - `replay(task, sql, cols=None)` and `grade(task, sql, real_passed, cols=None)` apply the same column selection to each fixture result before checking. `regrade_run` uses `answer_source` and grades `unreplayable` when it is `None`.
    - `final_sql` stays as it was, for reference.
  - `regrade_run(run_dir, tasks_path=commerce.TASKS_PATH) -> dict`: for every `<cond>/seed*/transcripts.jsonl` under the run dir, it grades each row whose `passed` is not None and returns `{cond: {"correct": n, "lucky": n, "wrong": n, "unreplayable": n}}` plus `"rows"` (one entry per attempt: `id`, `condition`, `task_id`, `grade`). It writes the same thing to `<run_dir>/regrade.json`.
  - CLI: `python -m ukaidb.bench.fixture_replay RUN_DIR [--tasks PATH]` prints a per-condition table and writes `regrade.json`.


## Semantic layer over MCP and the commerce demo (2026-12-12)

Tests: `tests/test_mcp_semantic.py`.

- **`UkaiTools(engine, agent_id, semantic: SemanticModel | None = None, catalog: Catalog | None = None)`:** each reader ToolBox gets `semantic` and `catalog`. When `catalog` is given, `engine.guards` is set to it, so `run_query` results carry guard `checks`.
- **New tool methods:**
  - `query_metrics(metrics, group_by=None, filters=None, order_by=None, limit=None, pool_id=None)` returns `{"status": "ok", "result": render_tool_result(<the ToolBox query_metrics payload: rows, sql, receipt>), "query_id": qid}`.
  - `explain_answer(query_id)` returns `{"status": "ok", "explanation": text}`, for this agent's own query ids only. Any other id is refused exactly like an unknown one.
  - Without a model, both return a structured error (`bad_semantic_request`, hint: start the server with `--semantic`).
- **`TOOL_NAMES`** stays the 12 base tools. `SEMANTIC_TOOL_NAMES = ("query_metrics", "explain_answer")`.
- **`build_server(engine, agent_id="mcp", semantic=None, catalog=None)`** registers the base tools, plus the semantic tools when `semantic` is given. In that case the server instructions say to prefer `query_metrics` for business metrics and to use `run_query` for anything the model doesn't cover. `serve_stdio` takes the same keywords.
- **CLI:** `ukai mcp` takes exactly one of `--lake ROOT` or `--db FILE` (a plain DuckDB file; pool tools then return whatever structured errors the backend gives), plus optional `--semantic PATH` and `--catalog PATH`. With `--db`, `--state` defaults to `<FILE>.state/`.
- **Demo:** `ukai demo-commerce [--db FILE] [--pace X]`. Without `--db` it builds a synthetic commerce database (`commerce.prepare(..., base=None, n_orders=3000)`) in a temporary directory and labels the run **SIMULATED data**. It makes no LLM calls and doesn't write to a `--db` it is given (the engine's state goes to a temporary directory). It uses `commerce_catalog_lean.json` and `commerce_semantic.json`.
  - **Acts**, each printed with `Out` from `server/demo.py`; every number comes from engine results:
    1. **The trap:** for C-T5-1 (net sales by segment), the task's naive SQL and its reference SQL run side by side and give different numbers, and the guard checks on the naive SQL are printed.
    2. **Governed metric:** the same question as a `query_metrics` request. The result equals the reference, and the printed request and receipt summary include `query_id` and `model_hash`.
    3. **Refusal:** `shipping_revenue` grouped by `product_category` is refused, and the error code and hint are printed.
    4. **Line filter:** shipping revenue in 2024 on orders with at least one Computers item, with the receipt note ("at least one line").
    5. **Audit:** `explain_answer` for act 2's query id, which includes "Verified".
  - It exits 0, or 1 when `--db` is missing or broken.

## Name: Ukai (2026-12-13)

- The product is called **Ukai**, not UkaiDB. It has no storage engine or executor of its own; DuckDB/DuckLake do that work, so "DB" overclaimed.
- The CLI stays `ukai`. The Python package stays `ukaidb`: renaming it touches about 100 files, and an unmerged branch touches many of them.
- `docs/history/` and earlier dated entries keep the old name, since they record what was true then.
