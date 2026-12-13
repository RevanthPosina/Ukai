# Ukai: plan

Status 2026-12-13: Phases 1–12 are done; see [results.md](results.md). The product direction is read-only answering agents (semantic layer and auditable answers). The original v1 milestone plan (Rust/DataFusion) is parked in [history/PLAN_v1.md](history/PLAN_v1.md).

## Build plan v2 (current)

Build a Python control layer over DuckDB first, prove each idea with numbers, then move hot paths to DataFusion. Laptop and free tiers only: local Parquet plus MinIO, no cloud spend. North Star: a thesis, reproducible benchmark and write-up good enough to show engineers and founders at Databricks and other database companies.

**Tools:** Claude Code in VS Code for building and tests; Claude chat for design review and honest critique; Claude agents as the live workload; DuckDB, PyArrow, Parquet, MinIO, datafusion-python (later), Arrow Flight SQL, MCP Python SDK, pytest.

**Repo layout:** `ukaidb/` with `engine/` (fingerprint, cache, budgets, scorecard, branches), `server/` (Flight SQL + MCP), `bench/` (workloads, harness), `agents/` (Claude agent loop), `tests/`, `docs/`.

### Phase 1: Package the POC

- Split `agentdb_poc.py` and `scorecard_poc.py` into the `engine/` modules with one `AgentEngine` API.
- Fix known bugs: returned-per-scanned on cache hits; estimator uses actual rows from profiling after execution.
- pytest suite: cache equals fresh results, invalidation on snapshot bump, kill does not affect other sessions.

**Done:** `pytest` green; `python -m bench.synthetic` reproduces H1, H2, H3 numbers in one command.

### Phase 2: Real agent workload (validates the gap)

- Claude agent loop that answers 30 or more analytics tasks on a public dataset (NYC taxi or GitHub archive) with known ground-truth answers.
- Log every query: fingerprint, scan rows (actual), latency, outcome, task correctness.
- Report duplicate rate, wasted scan, and failure rate with and without the engine.

**Done:** findings table from real agent logs; go or pivot decision written down.

### Phase 3: Scorecard feedback loop

- Return the scorecard to the agent after every query; correctness dominates the score, cost is a tiebreaker.
- A/B: same tasks with and without scorecard feedback; held-out task set never used for tuning.
- Guard against reward hacking: penalize truncated or wrong answers more than any cost saving.

**Done:** tasks solved and rows scanned compared on held-out tasks, including any negative result.

### Phase 4: Borrowed OLAP techniques

- Multi-query sharing: concurrent agents with overlapping scans share one scan.
- Query-log-driven materialization: auto-build pre-aggregates for hot fingerprints, with decay so stale ones expire.
- Sort-key and skip-index style layout on Parquet (sorted row groups, min/max stats) to sharpen cost estimates.

**Done:** each technique shows a measured gain on the Phase 2 workload, or is dropped with the reason noted.

### Phase 5: Real branching and interfaces

- Replace view-overlay branches with Iceberg snapshots (pyiceberg, local catalog, MinIO).
- MCP server exposing run\_query, estimate\_cost, create\_branch, diff\_branch, scorecard.
- Optional: Arrow Flight SQL endpoint; move the hot path to datafusion-python.

**Done:** an MCP client (Claude) uses every tool; branch create is metadata-only on a large table, measured.

### Phase 6: Benchmark, demo, write-up

- Public repo, one-command benchmark versus plain DuckDB on the agent workload.
- Five-minute demo video: multiple Claude agents, dedup, budgets, scorecard, branches.
- Write-up: market today, the gap, your touches, numbers, honest limits.

**Done:** repo, demo and post published and linked from portfolio.

### Later phases

Phases 3 and 5-9 have their own plans in `docs/phaseN_plan.md`. Phase 10 ([phase10_plan.md](phase10_plan.md), proposed 2026-12-12) tests a repositioning as an *Agent Data Access Runtime*: semantic guards against a declared catalog, measured on a commerce warehouse with planted traps.

**Next phases (proposed 2026-12-12):**
- Phase 11 ([phase11_plan.md](phase11_plan.md)): the semantic layer and auditable answers. In build.
- Phase 11: **closed 2026-12-12, decision rule passed.** Held-out trap accuracy: L 48/48 vs D 77.1% and G 91.7% (a cross-run comparison, 1 seed).
- Phase 12 ([phase12_plan.md](phase12_plan.md)): **done 2026-12-12** (offline, $0).
  - 12A: structured SQL errors with specific hints. The most common agent error turned out to be a stray trailing `"` (27 of 39).
  - 12B: fixture replay. Graded "right for the right reasons", L is 66/66 correct, while D has 2 and G 4 answers that were right by luck, mostly time-zone conversion mistakes.
  - Lineage-scoped invalidation is parked.

**Phase 10: closed 2026-12-12.** The pre-registered decision rule was **not met**: held-out trap accuracy rose by +14.6 points against a +15 bar. Details and commands are in `docs/results.md`.
- **Full catalog (with SQL-pitfall warnings):** D solved 50/50 dev attempts with every trap avoided, a ceiling. Documentation that warns against specific SQL mistakes is enough for 8 tables. G was not run.
- **Lean catalog (business definitions only, added after the ceiling and declared as such):**
  - dev D trap accuracy: 60% (go)
  - held-out trap accuracy: D 77.1%, G 91.7%
  - control accuracy: 100% in both
  - guard median: 0.39 ms
  - G used 12% fewer input tokens per solved task
- **Biggest weakness:** false alarms. 64.5% of correct G attempts were warned at some point, mostly on exploratory queries, and 14.5% on their final query, mostly `fanout` on intentional line counts.
- **Built and kept:**
  - guards (`engine/guards.py`, advisory) and the governed catalog with full/lean docs modes
  - the Contoso-based commerce warehouse with planted traps, its 32 tasks and the committed truth file
  - condition G and the bench flags `--catalog` and `--save-transcripts`
- **If reopened:**
  - silence `fanout` on counts of the one side and on 0/1 indicator sums
  - then a fresh dev and held-out cycle with ≥ 3 seeds and a new pre-registered rule. Don't add seeds to this run.
  - Budget left: about $0.71 of the $5 cap.

### Start here

- [ ] Create the repo and move the two POC files in
- [ ] Pick the dataset and write 30 tasks with ground-truth answers
- [ ] Run Phase 1 with Claude Code

### Design decisions and gaps (added Nov 17)

**Name: UkaiDB, renamed Ukai on 2026-12-13** (it is a runtime over DuckDB, not a database; the package stays `ukaidb`). After ukai, Japanese cormorant fishing, where trained birds on a leash fetch exactly what the fisherman needs. Agents are the cormorants, budgets are the neck ring and cord, the scorecard is the fire-basket light, and branches are called pools (`ukai pool create`). CLI is `ukai`, Python package `ukaidb`. The name signals control and efficiency, not raw speed; speed claims come from benchmarks. The POC file keeps its old name, `agentdb_poc.py`.

**Foundation: columnar, not Postgres.** Build on DuckDB now and DataFusion later, over Parquet then Iceberg. Databricks Lakebase is Postgres (Neon lineage), so staying analytical keeps us off their turf. Borrow these Postgres ideas, not its engine:

- `ANALYZE`-style statistics (histograms, most-common values, distinct counts) to fix the weak cost estimator.
- `pg_stat_statements`-style query fingerprinting, which is already our cache key.
- MVCC snapshots as the model for branches and cache invalidation.
- `EXPLAIN ANALYZE` actual-versus-estimated rows as a scorecard signal.

**Storage encoding: use it, don't build it.** Parquet already applies dictionary, run-length and bit-packing encoding, which is the equivalent of ClickHouse LowCardinality. DuckDB adds FSST for high-cardinality strings. Sort columns for run-length wins and use row-group min/max and bloom filters for skipping. Our touch: expose each low-cardinality column's distinct values and each column's min/max through the MCP schema tool, so agents stop inventing filter values and the estimator gets real inputs.

**Demo UI.** CLI is the core: `ukai run`, `bench`, `branch`. On top of it, one Streamlit page that runs the same agent task against plain DuckDB and UkaiDB side by side, with a live scorecard, cache hits, budget kills and branch creation. Add a 3-minute recording and the MCP server so anyone can plug it into Claude Desktop or Claude Code.

**Gaps to close.**

- **Concurrency:** the POC shares one DuckDB connection, and `interrupt()` kills everything on it. The "other sessions unaffected" check ran sequentially. Use one cursor per session. Done: agent A's runaway is killed while agent B's query completes.
- **Real data:** replace the synthetic table with a public dataset (NYC taxi or ClickBench hits) and tasks with known answers.
- **End-to-end cost:** report LLM tokens and turns per solved task, not only database rows.
- **Fair baselines:** plain DuckDB and ClickHouse local, cold and warm, repeated runs with variance.
- **Security:** read-only roles, a statement allowlist, and treat returned cell values as untrusted input to the agent (prompt injection through data).
- **Cost units:** estimate bytes scanned, then dollars, instead of rows.
- **Log schema first:** define the query log and an idempotency key before Phase 2, since the cache, materializations and scorecard all rebuild from it.

### Prior art and techniques to use (read before Phase 2)

The closest prior art is a CIDR 2026 vision paper from Berkeley. Cite it, and position this project as a working implementation plus benchmark of parts of that vision.

| Source | What it says | How to use it here |
| --- | --- | --- |
| [Supporting Our AI Overlords: Agent-First Data Systems (CIDR 2026)](https://arxiv.org/abs/2509.00997) | Agents produce "agentic speculation": high-volume, redundant, heterogeneous, steerable probing | Use its four properties as the thesis vocabulary; dedup = redundancy, scorecard = steerability, budgets = scale |
| [BridgeScope (CIDR 2026)](https://vldb.org/cidrdb/2026/bridgescope-a-universal-toolkit-for-bridging-large-language-models-and-databases.html) | Fine-grained LLM tools aligned with DB privileges and transactions | Model the MCP tool set and per-agent permissions on it |
| [Verifying LLM query rewrites with optimizers (CIDR 2026)](https://www.vldb.org/cidrdb/papers/2026/p33-narasayya.pdf) | Use the optimizer to check a rewrite is semantically sound | Check scorecard-suggested rewrites are equivalent before the agent trusts them; also guards result reuse |
| [Query Collaboration Protocol (CIDR 2026)](https://www.vldb.org/cidrdb/2026/a-vision-for-autonomous-data-agent-collaboration-from-query-by-integration-to-query-by-collaboration.html) | Agents share partial queries and intermediate results | Inspiration for cross-agent result sharing in Phase 4 |
| [ML4DB paper list](https://github.com/LumingSun/ML4DB-paper-list) | Includes NeurBench (workload drift) and Bespoke OLAP (VLDB 2026) | NeurBench-style drift tests for query-log-driven materialization |

**From DDIA (Designing Data-Intensive Applications, 2nd edition, Kleppmann and Riccomini):**

- Derived data and incremental view maintenance: treat the result cache and auto-materialized aggregates as derived data from the base tables, updated or invalidated from a change log, not ad hoc.
- The log as source of truth: the query log and snapshot log are append-only events; cache, materializations and scorecard rewards are all rebuildable from them.
- MVCC and snapshot isolation: branches are snapshots plus a private write set; reads pin a snapshot ID, which is also the cache key.
- Column storage, sort order and partitioning: sorted Parquet row groups with min/max stats feed both pruning and cost estimates.
- Idempotence and exactly-once: retried agent queries and writes must be safe to replay; give each agent request an idempotency key.
- Multi-tenancy and resource isolation: per-agent budgets and fair scheduling, so one runaway agent cannot starve the others.

**Industry techniques to borrow:** ClickHouse incremental materialized views, sparse primary and skip indexes, ORDER BY as sort key (from Redshift sort and dist keys); Snowflake snapshot-tied result cache and Cortex AI Gateway budgets; Databricks Lakebase copy-on-write branching; DuckDB morsel-driven parallelism; Pinot star-tree pre-aggregation. Do not pitch learned layout as new: Databricks already ships Liquid Clustering and Predictive Optimization.

**Differentiation to claim:** an open, reproducible agent-workload benchmark plus a measured scorecard feedback loop. The Berkeley paper is a vision; this project brings numbers.
