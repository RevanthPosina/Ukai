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
