# Phase 12: fixable SQL errors and fixture replay

Proposed 2026-12-12. Runs after Phase 11 (semantic layer). Neither part needs paid LLM runs.

The idea is borrowed from CI for SQL: a branch you can throw away, a check before execution, and deterministic test fixtures. It is adapted to agents that answer questions.

## 12A: binding errors an agent can fix in one turn

**Today:** every `run()` already asks the backend for an EXPLAIN before executing (for the estimate), so a missing column or table already fails before anything is scanned. The error the agent gets back is DuckDB's raw message.

**Build:**
- Classify binding failures into structured `UkaiError`s: an unknown column, an unknown table, an ambiguous column, and a type mismatch in a comparison.
- Each error gets a `hint` that gives:
  - the closest valid names (edit distance, with the table they belong to)
  - the columns of the table that was referenced
- Errors stay in the one-log-row rule.
- Check whether a failed bind debits the agent's rate quota or session budget; it should do neither. If it does, fix it.

**Measure (free):** from the saved Phase 10 transcripts, count binding errors per attempt and the turns to recover. Then rerun the recorded failing SQL through the new path to show the hint names the column the agent used next. The result is a before/after on turns lost, not an accuracy claim.

## 12B: replay against per-trap fixtures ("right for the right reasons")

**Problem:** the bench grades an answer against one dataset, so a query can be right by luck. For example, a missing status filter changes nothing if no order in the window is cancelled.

**Build:**
- **Trap fixtures** (`bench/commerce_fixtures/`): tiny hand-written tables, a few rows each, in which each trap is guaranteed to change the answer:
  - a cancelled order (T1)
  - a line with two refunds (T2)
  - a multi-line order with a shipping fee (T3)
  - EUR and GBP orders (T4)
  - a customer whose segment changed mid-window (T5)
  - fiscal year edges (T6)
  - a store-local date that crosses midnight UTC (T7)
  - `amount` ≠ `net_amount` (T8)

  The expected answers come from the reference SQL run on the fixture, and the fixture tests assert that each trap's naive SQL gives a different answer.
- **Replay by rewriting:** the agent's SQL is parsed (`json_serialize_sql`, as in `engine/fingerprint.py`). Every reference to a base table becomes a CTE of fixed rows (`WITH orders AS (VALUES ...)`), and the query runs in an isolated session. Real data is never touched, and a run is deterministic and free.
- **Re-grade** the agent's final SQL from every saved Phase 10 transcript. Classes:
  - **correct**: right on the real data and on the fixtures
  - **lucky**: right on the real data, wrong on the fixtures
  - **wrong**
- **Regression suite:** every semantic-layer model change must give the reference answer on every fixture (this joins `tests/test_semantic.py`).

**Measure (free):** the share of "lucky" answers per condition (D, G) in the Phase 10 lean runs. This is a re-analysis of runs already paid for, reported as such, and it does not change the pre-registered Phase 10 result.

## Parked: lineage-scoped invalidation

Recomputing or invalidating only the downstream tables of a changed derived table pays off when agents write data. The product decision is that agents only answer questions (2026-12-12), and the engine already invalidates per table snapshot (`ukai impact`, `ukai why`). Revisit if agent-built tables come back into scope.

## Design changes made at build time (2026-12-12, before any code)

- **Fixtures are generated, not hand-written.** Five small synthetic commerce datasets (seeds 1-5, 2,000 orders each) built by the same generator that plants every trap. A probe showed every trap task's naive SQL disagrees with its reference on at least one of the five. At 400 orders C-T7-3 (a single day) was dead on all five, which is why the size is 2,000. A test keeps this guarantee.
- **Replay runs in an isolated in-memory engine loaded with the fixture tables, instead of rewriting table references into CTEs.** It reaches the same goal (deterministic, free, never touches real data) without rewriting the agent's SQL. That keeps exact column types, and the agent's own CTEs, set operations and ORDER BY behave as they did originally.
- **12A keeps the error code `sql_error`** (agents and tests already rely on it) and adds structure in `details` plus a specific `hint`.
