# Ukai

**An analytics runtime for AI agents that answer questions about your data.** Agents now do much of the querying humans used to do, and they make different mistakes: they don't know what "net revenue" means at your company, they join tables in ways that silently double-count, and they explore by firing many near-duplicate queries. Ukai sits between the agents and the warehouse to make their answers **correct, explainable and bounded in cost**.

It runs on an embedded columnar engine (DuckDB, with DuckLake for snapshots) and exposes everything over MCP, so Claude or any MCP client can use it directly.

The name comes from *ukai*, Japanese cormorant fishing: trained birds on a leash fetch exactly what is needed. Agents are the cormorants, and Ukai is the leash.

## At a glance

Every number below comes from [docs/results.md](docs/results.md), which gives the exact command for each run. All agent runs use Claude Haiku on real data.

| question | result |
|---|---|
| Do agents fall into business-logic traps? | With only business definitions, agents avoided the planted traps on **77%** of held-out attempts (D). |
| Do Ukai's guards help? | **77.1% → 91.7%** trap accuracy (+14.6 points) with the same docs, **12% fewer** input tokens, **0.39 ms** median per check. This was short of the **+15** bar fixed before the run, and it is reported as not met. |
| Does a semantic layer fix it? | **Yes, on the questions it covers:** agents using governed metrics got **48/48** trap attempts right, against 77.1% writing their own SQL, with **16% fewer** input tokens. All 18 control attempts outside the model fell back to raw SQL correctly. This passed its pre-registered rule; it is one seed and compared with an earlier run. |
| Is it just a docs problem? | Partly. With docs that also warn against each SQL pitfall, agents solved **50/50** dev attempts with no guards at all. |
| Does reuse cut warehouse work? | **−57%** rows scanned per attempt (cache + derivation), with accuracy unchanged. |
| What does the layer cost? | **+7.5 ms** per query warm (median) over plain DuckDB. |

## Why a database for agents

A human analyst writes a few careful queries and knows the business. An agent writes many quick ones and knows only what it is told. Agent clients need:

| need | what Ukai does |
|---|---|
| **Know the business meaning** | A governed catalog (definitions, keys, grain, history tables, currencies, deprecated columns) and **semantic guards**: static checks on every query's SQL that warn about a missing required filter, fan-out from a join, mixed currencies, or a deprecated column. |
| **Explain every answer** | A provenance graph over the query log and write events answers where a number came from, and what made it stale (`ukai lineage`, `ukai impact`, `ukai why`, the `explain_result` tool). Every `run()` writes exactly one log row. |
| **Bound cost** | An estimate before execution, per-session budgets and per-agent quotas, a wall-time kill that touches only the offending session, and structured errors with hints instead of tracebacks. |
| **Stop paying for repeats** | An exact-result cache, single-flight dedup of identical in-flight queries, and *derivation*: answering a query from a cached broader result. |
| **Isolation** | Private branches ("pools") pinned to a snapshot, with diff, merge, rebase and row-level conflict checks. Creating one writes no data. |
| **A tool interface, not a SQL prompt** | An MCP server (12 tools, plus `query_metrics` and `explain_answer` with a semantic model), plus `ukai explain`, a dry run that shows what the engine would do with a query without running it. |

This is a learning and portfolio project. It implements and measures ideas from published work rather than claiming new ones; see [docs/history/RESEARCH.md](docs/history/RESEARCH.md).

## Results

### Correctness: a semantic layer with auditable answers (Phases 11–12)

Agents can ask for governed metrics instead of writing SQL:

```json
{"metrics": ["net_sales"], "group_by": ["customer_segment"], "filters": [{"dimension": "business_year", "op": "=", "value": 2024}]}
```

- **The rules are written once and reviewed:** currency conversion, store-local business days, the fiscal calendar, refunds summed per line, and the segment valid at order time are all compiled in.
- **Requests that would double-count are refused,** such as shipping fees grouped by product category.
- **Every answer comes with a receipt,** and `ukai explain-answer <query_id>` explains it in plain words. The explanation is checked against the current model and flags the answer as stale if the data has changed since.
- **Offline result:** the layer's answers equal the reference SQL on all 25 commerce tasks it can express, on both the synthetic and the Contoso data. 7 tasks are deliberately left out of the model, to test the fallback to raw SQL.

**With agents** (held-out, Claude Haiku, 1 seed; D and G are from an earlier run on the same tasks):

| | D: raw SQL | G: raw SQL + guards | L: semantic layer |
|---|---|---|---|
| trap accuracy | 77.1% | 91.7% | **100%** (48/48) |
| control accuracy | 100% | 100% | 100% |
| input tokens per solved task | 66,434 | 58,274 | **56,091** |
| LLM turns per solved task | 15.2 | 13.9 | **10.6** |

Every trap attempt used `query_metrics`. Every control question outside the model was answered with raw SQL. The layer was designed to cover these trap questions, so this shows that agents adopt it and that it works; it doesn't show accuracy on questions the model wasn't built for.

**Right for the right reasons (Phase 12, offline):** each answer's query was replayed on 5 generated datasets where every trap fires.
- L: 66/66 held-out attempts correct.
- Raw SQL: D had 2 and G 4 answers that were right only by luck on the real data, mostly time-zone conversions that happened not to matter.
- SQL errors now come back with structured details and specific hints. The most common agent error was a stray trailing `"`, at 27 of 39.

Try it with `uv run ukai demo-commerce` (no LLM calls), or connect it to Claude Code with `ukai mcp --semantic` (see Quickstart).

### Correctness: planted traps on a real commerce warehouse (Phase 10)

**Data.** The [Contoso V2](https://github.com/sql-bi/Contoso-Data-Generator-V2-Data) sample (MIT): 33,644 real orders in five currencies with daily exchange rates. Generated on top: cancellations, refunds, customer-segment history, a July fiscal year and store time zones. There are 8 trap types, each of which changes the right answer:

| trap | what goes wrong |
|---|---|
| T1 | counting cancelled orders as revenue |
| T2 | refunds joined at line grain (fan-out) |
| T3 | an order-level fee summed after joining lines |
| T4 | adding up different currencies |
| T5 | using the current customer segment instead of the one valid at order time |
| T6 | calendar year instead of fiscal year |
| T7 | UTC date instead of the store's local business day |
| T8 | a stale legacy `amount` column |

There are 32 tasks (24 trap tasks, 8 controls), split into dev and held-out sets. A decision rule for the guards was written down before any held-out run.

**Results:**
- **Full docs (definitions plus explicit pitfall warnings):** agents without guards were right on 50/50 dev attempts. This is a ceiling: docs that warn against each mistake work well at 8 tables.
- **Lean docs (business definitions only, as in most real catalogs).** This condition was added *after* the ceiling, and the plan says so. Held-out, 3 attempts per task:

| | D: no guards | G: guards | bar set in advance |
|---|---|---|---|
| trap accuracy | 37/48 = 77.1% | 44/48 = 91.7% | +15 points: **not met (+14.6)** |
| control accuracy | 100% | 100% | within 2 points: met |
| guard time, median | n/a | 0.39 ms | ≤ 5 ms: met |
| input tokens per solved task | 66,434 | 58,274 | ≤ +25%: met (−12%) |

- **False alarms are the weak spot.** The guards warned on 64.5% of correct attempts at some point, mostly on exploratory queries. On 14.5% they warned on the final query, mostly fan-out warnings on deliberate line counts.

### Earlier work: query cost (Phases 2–9)

The project started as a cost-control layer for agents. That work still ships in the engine (cache, derivation, budgets, pools), and the study code behind these numbers is in `src/ukaidb/bench/legacy/`, with plans and transcripts in `docs/history/`.

**Reuse across agents (Phase 6):**

20 analytics questions over NYC taxi (9.55M rows) and ClickBench hits (1M rows), 10 attempts per question, 4 concurrent agents, 3 seeds:

| | A: no reuse | B: cache + dedup | D: B + derivation |
|---|---|---|---|
| rows scanned per attempt, held-out tasks | 7.36M | 4.30M (−42%) | 3.15M (−57%) |
| queries served by reuse (held-out) | 0 | 63% | 70% |
| attempt accuracy (held-out) | 94.7% | 96.3% | 95.7% |
| derived answers checked against fresh execution | | | 54 of 54 match |

- **Branching** on 9.55M rows: a pool is created in 57 ms with 0 bytes written.
- **Live MCP session:** Claude Haiku cleaned 115,895 bad trips in a pool, checked for conflicts, rebased and merged, for $0.017 ([transcript](docs/history/mcp_session.md)).
- **Provenance:** after the merge, `explain_result` reported the agent's earlier answer as stale and named the merge that caused it.

### What did not work (also measured)

- **Guards didn't clear their pre-registered bar:** +14.6 points against +15, from one seed. Too many false alarms (see above).
- **Single-attempt agents don't repeat themselves:** with 1 attempt per question, duplicate queries were 0% and the cache saved nothing. Reuse pays off with parallel or best-of-k agents.
- **A single-table metrics tool didn't pay off on taxi:** input tokens rose about 25%, rows scanned rose 2–6%, and held-out accuracy fell 5 points.
- **Scorecard feedback to agents** changed neither accuracy nor cost. Its cross-join warning had 27 of 27 false positives (since fixed).
- **Roll-up and filter derivation** found 0 opportunities, so only simple projections ship. **Stashed per-shape estimates** had nothing to work on. **Sorting the table by time** gained −0.7%.

## Architecture

```mermaid
flowchart LR
  subgraph Agents
    C1[Claude agent] --- C2[Claude agent] --- MCP[MCP client]
  end
  C1 & C2 --> TB[agents/tools.py<br/>untrusted-data envelope]
  MCP --> SRV[server/mcp.py<br/>12 tools + semantic tools,<br/>per-agent pools]
  CAT[(governed catalog<br/>definitions, keys, rules)] --> TB
  TB & SRV --> E[engine/api.py AgentEngine]
  subgraph Engine run pipeline
    E --> S1[safety] --> S2[fingerprint] --> S4[idempotency]
    S4 --> S5[exact cache / derivation] --> S6[single-flight]
    S6 --> S7[estimate + admission] --> S8[execute + watchdog]
  end
  CAT --> G[semantic guards<br/>advisory checks on the SQL]
  E --> G
  S8 --> LOG[(query log + provenance)]
  S8 --> BE[backend/base.py protocol]
  BE --> DDB[(DuckDB)]
  BE --> DL[(DuckLake: Parquet + catalog<br/>pinned pools)]
```

The engine, agent and bench code use only the Backend protocol, so the engine underneath can be swapped.

## Quickstart

```bash
uv sync
uv run pytest -q                       # 592 tests
uv run ukai init --synthetic 50000     # small synthetic tables
uv run ukai run "SELECT city, count(*) FROM trips GROUP BY 1" --json
```

Build the commerce trap warehouse. First download `parquet-100k.7z` from the `ready-to-use-data` release of [sql-bi/Contoso-Data-Generator-V2-Data](https://github.com/sql-bi/Contoso-Data-Generator-V2-Data) and extract it to `data/raw/contoso/parquet/`:

```bash
uv run python -m ukaidb.bench.commerce --base data/raw/contoso/parquet --db data/commerce.duckdb
```

Run an agent on it with the lean catalog and guards. This makes paid API calls; `--max-usd` caps the spend:

```bash
uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D,G --split heldout --attempts 3 --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --catalog src/ukaidb/bench/commerce_catalog_lean.json --out data/runs --max-usd 0.45
```

See the semantic layer in two minutes. This makes no LLM calls; without `--db` it runs on generated data:

```bash
uv run ukai demo-commerce --db data/commerce.duckdb
```

Use it from Claude Code as an MCP server, with governed metrics (`query_metrics`, `explain_answer`), guard warnings on raw SQL, and the 12 base tools:

```bash
claude mcp add ukai -- uv --directory /path/to/ukai run ukai mcp --db data/commerce.duckdb --semantic src/ukaidb/bench/commerce_semantic.json --catalog src/ukaidb/bench/commerce_catalog_lean.json
```

Or over a DuckLake, with pools:

```bash
claude mcp add ukai -- uv --directory /path/to/ukai run ukai mcp --lake data/lake
```

Reproduce the free studies (taxi and hits data instructions are printed):

```bash
uv run python -m ukaidb.bench reproduce
```

## Limits

- One model (Claude Haiku), one laptop, and few seeds. The Phase 10 comparison rests on 48 trap attempts per condition from one seed.
- The guards are advisory and static. They catch known error classes against a declared catalog; they don't know the truth.
- Derivation is limited to rename, subset, LIMIT prefix and reorder.
- Pools: nested pools can't be merged yet, and row identity is the DuckLake rowid (no primary keys).

## Docs

[PLAN](docs/PLAN.md) · [DECISIONS](docs/DECISIONS.md) · [RESULTS](docs/results.md) · [Phase 10](docs/phase10_plan.md) · [Phase 11](docs/phase11_plan.md) · [Phase 12](docs/phase12_plan.md) · [earlier phases and transcripts](docs/history/) · [RESEARCH](docs/history/RESEARCH.md) · [WRITEUP (cost story)](docs/WRITEUP.md)

License: MIT.
