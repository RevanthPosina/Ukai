# Ukai: first plan (v1, superseded)

The original milestone plan (a Rust/DataFusion engine). Superseded by Build plan v2 in [../PLAN.md](../PLAN.md); kept for the record. The Rust rewrite is parked.

## Thesis (what you are actually building)

A small analytical engine tuned for the workload shape of AI agents: bursty, redundant, exploratory, unattended. Snowflake and Databricks already ship an AI gateway, a business ontology, and Lakebase branching for Postgres. The open gap to test is **engine-level workload awareness for analytics**: query dedup and result reuse across agents, per-agent cost budgets enforced mid-query, and cheap copy-on-write branches over analytical (Parquet/Iceberg) data. Do not build a semantic layer and do not write a storage engine from scratch.

**Portfolio framing:** this is a senior data-infra project. The deliverable is a working engine, a reproducible benchmark against DuckDB and ClickHouse on an agent-shaped workload, and a write-up of what you learned.

## Open-source building blocks

- **Execution engine:** Apache DataFusion (Rust). Embeddable, with planner and optimizer hooks. Best base for custom query control.
- **Alternative engine:** DuckDB, if you want faster time to a demo. Less hookable at the planner level.
- **Storage format:** Parquet on local disk or S3-compatible storage (MinIO for local).
- **Table format and branching:** Apache Iceberg (iceberg-rust) or Delta. Snapshots give you branching nearly for free. Also study lakeFS and Nessie for branch semantics.
- **Wire protocol:** Arrow Flight SQL, so any client or agent can connect.
- **Agent interface:** an MCP server exposing query, estimate-cost, and branch tools.
- **Plan canonicalization:** Substrait and DataFusion plan serialization; study Apache Calcite for normalization ideas.
- **Observability:** OpenTelemetry traces plus a plain query log table.
- **Benchmarks:** ClickBench, TPC-H via DuckDB's generator, and a custom synthetic agent workload you write.

## Where Claude fits

- **Claude Code:** scaffolding the Rust workspace, writing DataFusion optimizer rules and physical operators, test generation, refactors.
- **Claude chat:** design reviews, reading DataFusion and Iceberg internals, drafting the benchmark harness, critiquing your results honestly.
- **Claude as the load generator:** use LLM agents to produce the realistic, messy query workload you benchmark against. This is also your demo.

## Milestone 0: Validate the gap

**Subtasks**

- Write down three hypotheses: agents issue highly redundant queries; agents overrun cost with no mid-query control; agents need cheap writable branches on analytical data.
- Build a throwaway agent loop (Claude plus DuckDB on a public dataset such as NYC taxi or GitHub archive) and log every query across 20 or more varied tasks.
- Measure percent of duplicate or near-duplicate queries, distribution of bytes scanned per query, and percent of failed or hallucinated queries.
- Talk to 5 to 10 people running text-to-SQL or analytics agents in production.

**Done criteria**

- A one-page findings doc with real numbers from your query log.
- At least one hypothesis confirmed with data strong enough to justify building. If none are, pivot the thesis before writing engine code.

## Milestone 1: Baseline engine

**Subtasks**

- Rust workspace with DataFusion as the core. Register Parquet tables from local disk and MinIO.
- Arrow Flight SQL server so a standard client can connect.
- Query log recording fingerprint, bytes scanned, duration, and caller identity for every query.
- Benchmark harness running a ClickBench subset and your agent workload against your engine, DuckDB, and ClickHouse.

**Done criteria**

- Engine answers a ClickBench subset correctly (results match DuckDB).
- Harness produces a reproducible results table with one command.
- Performance is within a sane factor of DuckDB. Raw speed is not the goal; correctness and a fair baseline are.

## Milestone 2: Workload-aware result reuse

**Subtasks**

- Canonicalize plans (normalize aliases, predicate order, projection order) into a stable fingerprint.
- Result cache keyed by fingerprint plus table snapshot ID, invalidated on new snapshots.
- Subsumption: serve a narrower query (extra filter or fewer columns) from a cached broader result when provably safe.
- In-flight dedup: concurrent identical queries share one execution.

**Done criteria**

- On your recorded agent workload, measurable reduction in bytes scanned and p95 latency versus the Milestone 1 baseline.
- A correctness suite proving cached answers equal fresh answers across snapshot changes.
- Cache hit rate and savings visible in the query log.

## Milestone 3: Budgets and guardrails

**Subtasks**

- Cost estimator from Parquet metadata and statistics (estimated bytes scanned and rows) before execution.
- Per-agent and per-session budgets (bytes, wall time, rows returned) enforced at admission and during execution via cancellable streams.
- Structured, agent-readable errors: when a query is rejected or killed, say why and suggest a cheaper rewrite (partition filter, sample, narrower projection).
- Dry-run and estimate tool exposed over MCP.

**Done criteria**

- A runaway query is killed at its budget limit without affecting other sessions.
- Estimator error versus actual bytes scanned is measured and reported.
- Demo: an agent hits a budget, reads the structured error, and retries cheaper without human help.

## Milestone 4: Copy-on-write branching

**Subtasks**

- Use Iceberg snapshots (or a minimal custom manifest layer) so a branch is a metadata pointer, not a data copy.
- Branch, write, diff, and merge or discard operations.
- Agent writes (derived tables, scratch results) land only in the branch; the production snapshot is untouched.
- Garbage collection of orphaned files from discarded branches.

**Done criteria**

- Creating a branch of a multi-gigabyte table is constant time with zero data copied (measured).
- Isolation test: two agents write to separate branches concurrently with no interference.
- Merge or discard works and storage is reclaimed.

## Milestone 5: Agent interface and demo

**Subtasks**

- MCP server exposing run\_query, estimate\_cost, create\_branch, diff\_branch, and explain\_result (lineage).
- Lineage: each result records the snapshot, branch, and plan that produced it.
- A scripted multi-agent demo: several Claude agents analyze the same dataset in parallel with dedup, budgets, and branches visibly working.

**Done criteria**

- A recorded demo under five minutes showing your engine versus plain DuckDB on the same agent task, with side-by-side cost and latency numbers.
- Any MCP client can connect and use every tool.

## Milestone 6: Benchmark and write-up

**Subtasks**

- Final benchmark: your engine versus DuckDB and ClickHouse on ClickBench (honest baseline) and on the agent workload (where you should win).
- Publish the workload generator so others can reproduce.
- Blog post covering the thesis, what Snowflake and Databricks already ship, what the open-source gap still looks like, and your measured results including where it did not help.
- Clean README, architecture diagram, and a short design doc.

**Done criteria**

- Repo is public with one-command benchmark reproduction.
- Write-up states results honestly, including negative findings.
- Project is linked from your portfolio and resume with one concrete headline number.

## Risks and how to cut them

- **Gap turns out thin:** Milestone 0 exists to catch this early. Pivot to whichever hypothesis the data supports.
- **Scope creep into a full database:** stay on DataFusion and Iceberg; your code is the control plane, not the storage engine.
- **Cache correctness bugs:** write the equivalence test suite before the optimizer rules, not after.
- **Looks like a toy:** the reproducible benchmark and the honest write-up are what make it credible to senior data-infra interviewers.

## First actions

- Pick the dataset and write the throwaway agent loop.
- Capture and analyze 200 or more agent-generated queries.
- Decide go or pivot based on the numbers.
- Only then create the Rust workspace.
