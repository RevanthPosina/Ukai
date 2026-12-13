# Phase 11: semantic layer and auditable answers

**Goal.** Agents that answer business questions ask for **governed metrics**, not raw SQL. Every answer comes back with a **receipt**, and a human can later get a plain-language **explanation** of any number, checked against the model and the log. Raw SQL with guards (Phase 10) stays as the fallback for questions the model doesn't cover.

**Why.** Phase 10 showed agents fall into business-logic traps when the docs only define terms (77% trap accuracy). Guards caught many of these mistakes after the fact (+14.6 points). A semantic layer avoids them by construction: the joins, filters, currency conversion, time zones and history rules are written once, in the model, and reviewed.

## What gets built

1. **Model** (`bench/commerce_semantic.json`, written by the lead):
   - Two bases: order grain and line grain. Each is a SQL view written once, the way dbt semantic models sit on a model SQL.
   - 11 dimensions, each tagged with the grain it belongs to.
   - 6 metrics, each with a grain, an aggregation, an expression and an optional filter.
2. **`engine/semantic.py`**: load and hash the model, describe it for agents, compile a request to SQL, run it through `engine.run()`, build a receipt, and explain an answer from the log.
3. **The log records each request.** `engine.run(..., annotation=)` stores the semantic request and model hash in a new `annotation` column, so every answer can be audited from the log alone.
4. **Agent tools** `query_metrics` and `explain_answer` in the ToolBox. **Condition L** (D + guards + semantic layer) in the bench, with `--semantic`.
5. **CLI:** `ukai explain-answer` for humans.

## Grain rules (correct by construction)

- A request's metrics must all share one grain, or it is refused with a hint.
- Grouping an order-grain metric (such as shipping) by a line-grain dimension (such as category) is refused: it would double-count.
- Filtering an order-grain metric on a line-grain dimension means "orders with at least one matching line". The receipt says so in words.

## Coverage

All 24 trap tasks and C-N-8 can be expressed as metric requests. C-N-1 to C-N-7 (customers, stores, products, quantity, refund records, segment changes) can't, on purpose: they test the fallback to raw SQL.

## Measurement (later, paid, each run gated)

- Condition L vs D vs G on the held-out split with the lean catalog.
- Measured: trap and control accuracy, **adoption** (attempts that used `query_metrics`), **coverage fallback** (out-of-model tasks still solved through raw SQL), tokens.
- The decision rule is written before the run.

Offline acceptance comes first: for every expressible task, the layer's answer equals the reference SQL's answer on both bases.

## Pre-registered rule for the held-out L run (2026-12-12, before the run)

**Run:** `--condition L --split heldout --seeds 1 --attempts 3 --catalog src/ukaidb/bench/commerce_catalog_lean.json --semantic src/ukaidb/bench/commerce_semantic.json --max-usd 0.25`, with Claude Haiku. Budget allows only L, so it is compared with the D and G held-out lean results already recorded in `docs/results.md` (run `20261212-192614-d332`: same tasks, model, catalog and attempts, run at a different time). This is a cross-run comparison, and it will be reported as one.

**L passes if all of these hold:**
1. Held-out trap accuracy ≥ D + 15 points, i.e. ≥ 92.1% (at least 45/48). This is the same bar G missed.
2. Control accuracy within 2 points of D's 100%, i.e. 18/18. Five of the six held-out controls are outside the model, so this tests the fallback to raw SQL.
3. LLM input tokens per solved task ≤ D's 66,434 + 25%.

**Reported, not gated:**
- semantic adoption (attempts with at least one successful `query_metrics` call)
- semantic-only attempts
- trap accuracy per trap
- G for reference

If the cap cuts the run short, the result is reported as truncated and the rule is judged on the attempts that ran, with the best and worst cases shown.
