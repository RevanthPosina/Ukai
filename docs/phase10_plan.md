# Phase 10 plan: semantic guards (does a runtime cut wrong answers?)

Written 2026-12-12. Status: **plan only.** Nothing here is approved for spend or download yet. Each gated step below says what needs a yes. LLM spend so far is about $3.68 of the $5 cap, which leaves about $1.32.

## Why this phase

Phases 1-9 made agent SQL cheaper: caching, single-flight, derivation, budgets, branches, a metrics layer. Phase 9 showed that this line of work has plateaued. Queries per attempt are already about 1.2, cache hit rates are 0.63-0.71, and the metrics layer reduced no scans.

Accuracy on the taxi/hits tasks is 93-100%. That isn't because agents are good at semantics: **every task spells its definitions out in the question** (for example, T01: "pickup_at from 2024-01-01 00:00:00 up to but excluding 2024-02-01"). Phase 9's held-out failures were Cyrillic copy errors, not semantic mistakes. The current workload can't show whether a runtime makes answers more correct.

New positioning (to test, not to assume): **Agent Data Access Runtime.** A governed execution layer between agents and an analytical engine. It knows what the data means, warns when a valid query is semantically wrong, runs it safely and within budget, and records which data and definitions produced the answer. The efficiency work becomes the substrate (log, fingerprints, provenance, budgets), not the headline.

Claims we will **not** make: that the runtime knows whether an answer is true. It can detect *known classes* of semantic error before execution and attach evidence afterwards. That is what this phase measures.

Prior art:
- semantic layers: dbt MetricFlow, Cube, LookML
- BIRD's "evidence" (external knowledge per question)
- Spider 2.0's documentation inputs
- data contracts and dbt tests (declared keys, accepted values)
- query linters (SQLFluff and similar)

The proposed contribution is **runtime enforcement on agent workloads with a measured effect**, not a new technique.

## Question

On questions phrased the way a business user asks them ("net revenue last fiscal quarter"), with the business definitions available to every agent as documentation:

**do semantic guards (static checks on the parsed SQL against a declared catalog, returned as warnings) reduce wrong answers, without hurting accuracy on trap-free questions and without much cost?**

## Data: Contoso V2 base + generated trap overlay

- **Base:** Contoso Data Generator V2 ready-made data (sql-bi, MIT): `parquet-100k.7z`, 9 MB, from the `ready-to-use-data` release of sql-bi/Contoso-Data-Generator-V2-Data.
  - It has customers, stores, products, dates, currency exchange rates, and sales/orders with order and delivery dates, local currency and an exchange rate.
  - **Column names are to be verified after download.** The overlay adapts to them.
  - **Gate: download needs the user's yes.** The file goes to `data/raw/contoso/` (gitignored).
  - **Fallback:** if the download is refused or the columns don't fit, `bench/commerce.py` generates a synthetic base with the same table shapes (as `synthetic.py` does for taxi). The overlay and tasks don't change.
- **Overlay** (`src/ukaidb/bench/commerce.py`, deterministic from a seed, no new dependencies). It writes `data/commerce.duckdb` through the engine:

| Trap | Overlay adds | The naive query that falls in |
|---|---|---|
| T1 cancelled | `orders.status` with values placed/shipped/cancelled (~8% cancelled) | revenue that includes cancelled orders |
| T2 refunds | a `refunds` table (order_key, line, refund_amount, refund_ts); net = gross - refunds | ignores refunds, or joins refunds line by line and duplicates them |
| T3 grain | `orders.shipping_fee` at order grain next to `order_lines` | `SUM(shipping_fee)` after joining lines (fan-out) |
| T4 currency | amounts in local currency (several currencies) | sums local amounts as if they were USD |
| T5 SCD2 | `customer_history` (customer_key, segment, valid_from, valid_to) | joins on customer_key without an as-of predicate (fan-out), or uses the current segment |
| T6 fiscal | `fiscal_calendar`, with the fiscal year starting 1 July | treats "Q2" as calendar Apr-Jun |
| T7 timezone | `order_ts` in UTC, `stores.tz`; business days are store-local | buckets days in UTC |
| T8 lookalike column | `gross_amount`, `net_amount`, and a deprecated `amount` | aggregates the wrong or deprecated column |

- **Catalog** (`src/ukaidb/bench/commerce_catalog.json`, trusted, ours). For each table it holds:
  - its grain and primary key
  - column descriptions
  - money columns and their currency column
  - deprecated columns, each pointing to its replacement
  - required filters for governed measures (for example `orders.status <> 'cancelled'`)
  - SCD tables and their validity columns
  - the reporting timezone and fiscal calendar

  Business definitions are written once, in prose, in the catalog.

## Tasks and ground truth

- **Count:** 24 trap tasks (3 per trap) plus 8 control tasks (no trap).
- **Split:** `dev` = 1 per trap + 2 controls (10 tasks); `heldout` = 2 per trap + 6 controls (22 tasks).
- **Phrasing:** questions use business language with no definitions inline. The definitions live in the catalog, which every condition sees through `get_schema`.
- **Each task records:**
  - `trap` (T1-T8 or `none`)
  - `reference_sql`
  - `naive_sql`: the plausible wrong query
- **Ground truth** comes from `reference_sql` run directly on `data/commerce.duckdb`, as `datasets.py` does now, and is stored in `commerce_truth.json` with a hash of the data files.
- **Two guards against our own mistakes:**
  - **Live-trap test:** for every trap task, `naive_sql` must give a different answer from the truth (beyond the checker's tolerance). A trap that doesn't change the answer measures nothing.
  - **Independent recompute:** for one task per trap, the truth is also computed in Python/PyArrow from the overlay's in-memory tables, without SQL, and must match `reference_sql`.

## Guards (the runtime part)

`src/ukaidb/engine/guards.py` works on the AST that `fingerprint.parse`/`derive.analyze` already produce, so there is no second parser and no new dependency. Each check returns:

`{check, severity: "warn", message, hint, evidence}`

| Check | Fires when | Traps it targets |
|---|---|---|
| `required_filter` | a governed measure is aggregated from a table without that table's required predicate | T1 |
| `fanout` | an additive aggregate (SUM/COUNT/AVG) over a column of table A, where A is joined to table B on a key that isn't B's declared primary key (B is finer-grained or SCD) | T2, T3, T5 |
| `currency_mix` | SUM/AVG over a money column, with no conversion join and no single-currency filter | T4 |
| `deprecated_column` | the query reads a column the catalog marks as deprecated; the warning names the replacement | T8 |
| (none) | no static check is planned for T6 fiscal or T7 timezone | T6, T7 are **built-in controls**: a gain there would point to noise or a prompt effect, not to the guards |

- **Where warnings appear:** in the `run_query` tool result under `checks` (inside the untrusted-data envelope, next to the existing scorecard fields), and in that query's log row as `checks`. The one-row-per-`run()` rule is unchanged.
- **Warnings never block** in this phase. A blocking mode is listed out of scope.
- **Answer receipt:** `submit_answer` returns and logs the query ids used, their snapshots, the catalog hash, and the checks that fired and whether a later query cleared them. This is built on `provenance.py`. It is recorded, not scored.

## Conditions

- **D:** cache + derivation (the current best), plus the catalog text in `get_schema`.
- **G:** D + guards.

The catalog text is identical in both, so the comparison is "same knowledge, plus enforcement". A "no docs" condition is out of scope: docs-vs-no-docs is already known to help, and it would cost a third paid arm.

## Measurement (pre-registered)

1. **Free:** a scripted (SIMULATED) dry run of D and G on `dev` checks the plumbing. It is not a result.
2. **Paid, gated: dev error analysis.**
   - Command: `uv run python -m ukaidb.bench run --agent claude --model claude-haiku-5-5 --condition D --split dev --seeds 1 --attempts 5 --save-transcripts --db data/commerce.duckdb --tasks src/ukaidb/bench/commerce_tasks.json --out data/runs --max-usd 0.15`
   - Then error analysis of the transcripts, using autopsy locally (notes, compare, SQL; Quail's GPU labelling is not used) or by hand.
   - Output: a table in `results.md` of which traps agents actually fell into and how.
   - **Checks and catalog may be revised after this step and are then frozen.** The commit hash is recorded before step 3.
3. **Paid, gated: held-out measurement.**
   - Command: the same as step 2, with `--condition D,G --split heldout --attempts 5 --max-usd 0.40`.
   - Estimate: 22 tasks × 5 attempts × 2 conditions = 220 attempts. At Phase 9's observed ~$0.0011-0.0013 per attempt, that's about $0.25-0.30. `bench estimate` runs first; stop if the estimate times the observed overestimate factor is above $0.40.
4. **Primary metric:** held-out attempt accuracy on **trap tasks**, G vs D.
5. **Secondary metrics:**
   - accuracy per trap
   - accuracy on control tasks
   - **guard false-alarm rate:** % of correct attempts with at least one warning (the false-positive proxy)
   - **guard flagged-wrong rate:** % of wrong attempts with at least one warning (the recall proxy). These per-attempt rates replace the query-level precision/recall first planned: the bench doesn't record which query produced the answer.
   - tokens and dollars per solved task
   - added guard latency per query (median and p90)
6. **Decision rule, fixed now.** G "helps" only if all of these hold:
   - held-out trap-task accuracy rises by **at least 15 points** over D, **and**
   - control-task accuracy is **within 2 points** of D, **and**
   - median guard latency is **≤ 5 ms per query**, **and**
   - LLM tokens per solved task rise by **≤ 25%**.

   Otherwise the result is negative or mixed and is recorded as such. The T6/T7 control traps are reported separately. 1 seed, so there is no variance estimate, and the write-up says so.
7. **Spend ceiling for the whole phase: $0.60**, asked for one step at a time. That leaves about $0.70 under the cap.

## Acceptance tests (lead writes these first, red)

- **`tests/test_commerce.py`** (offline, synthetic fallback base, small):
  - overlay invariants: cancel rate within bounds; refunds ≤ line amount; SCD2 intervals per customer don't overlap and cover the order dates; every currency has a rate on every order date; the fiscal calendar starts 1 July
  - determinism for a given seed
  - the live-trap property for every trap task (`naive_sql` ≠ truth)
  - the independent recompute matches `reference_sql` for one task per trap
- **`tests/test_guards.py`:** for each check, it fires on its trap's `naive_sql` and stays silent on that task's `reference_sql` and on every control task's `reference_sql`. Also:
  - unparseable SQL produces no warnings and no exception
  - checks never change results or cache behaviour (same rows, same outcome, with guards on and off)
  - the warning shape and the untrusted envelope
  - the log row carries `checks`, still one row per `run()`
- **`tests/test_harness.py` additions:**
  - condition G exists (D + guards)
  - D and G get byte-identical catalog text in `get_schema`
  - the report has trap/control accuracy and guard precision/recall rows
  - a scripted G run completes
- **Receipt:** `submit_answer` logs the query ids, snapshots, catalog hash and fired/cleared checks.

## Out of scope (listed, not built)

- A blocking/enforce mode, and asking the agent to confirm an ambiguous definition.
- Automatic rewrites (for example, adding the missing required filter).
- A "no docs" condition, and an M-style governed-metric tool over the commerce catalog.
- A BIRD subset for external validity. It's the natural follow-up if G helps; its gold answers need hand-checking first, because of published annotation-error findings.
- Guards in the MCP server (later, once the bench result is in).
- Quail GPU auto-labelling in autopsy (needs CUDA; Modal costs).

## Work breakdown and models

| Step | Who | Model |
|---|---|---|
| This plan; DECISIONS "Phase 10 contracts" (catalog schema, check shape, log field, receipt shape); red tests above | Lead | Opus |
| Download Contoso (gated); verify its columns; adjust the overlay mapping | Lead | Opus |
| `bench/commerce.py` overlay + fallback base, catalog JSON, 32 tasks, truth generation | `builder` | Sonnet |
| `engine/guards.py`, ToolBox `checks` field, receipt, condition G, report rows | `builder` | Sonnet |
| Review the guards diff (AST handling, no change to results or cache, one log row) and the task wording | Lead | Opus |
| Test/lint runs, scripted dry run, `bench estimate` | `runner` | Haiku |
| Paid dev run (gated) → error analysis → freeze → paid held-out run (gated) → results.md | Lead | Opus (analysis), Haiku agents (workload) |

Builder briefs are self-contained: the files to touch, the contract excerpt, and the red tests to make pass. Replies stay under 15 lines.

## Addendum (2026-12-12, after the dev run): lean-docs condition

**This condition was added after seeing the result it responds to, and the write-up must say so.** The full-catalog dev run (`docs/results.md`) hit a ceiling: D solved 50/50, with every trap avoided. The full catalog's definitions don't only say what business terms mean; they also warn against each SQL pitfall ("never sum shipping_fee after joining order_lines", "sum the refunds per line first", "amount is deprecated"). Most real catalogs stop at business definitions, so the full-catalog setting is an upper bound on documentation quality, not the typical case.

**Lean catalog** (`src/ukaidb/bench/commerce_catalog_lean.json`, `docs_mode: "lean"`):
- Business definitions only: what net revenue, net sales, gross sales and shipping revenue mean; the business day; currency conversion at the UTC order date; segment at order time; the fiscal year. Every task stays answerable.
- Neutral table and column descriptions, with grain and primary key (as in dbt docs).
- No SQL technique and no pitfall warnings. No deprecation notice: `amount` is "Line amount.", like a stale legacy column.
- `describe()` omits the history, required-filter, money and deprecation sections in lean mode.
- The machine rules (keys, SCD, required filters, money, deprecated) are **identical** to the full catalog's, so the guards behave the same. D and G see the same lean text.

**Pre-registered rule (fixed before any lean run):**
1. **Dev, paid, gated:** D with the lean catalog, dev split, 5 attempts, `--max-usd 0.12`.
   - **Go/no-go:** continue only if lean-D trap-task accuracy on dev is **≤ 85%**. That's the minimum headroom for G to show +15 points. Otherwise stop and record a second ceiling.
2. **Freeze.** The guards stay as committed. After the lean dev run they may change only to fix a false alarm on SQL that is correct, and any such change is recorded in results.md with its commit, before step 3.
3. **Held-out, paid, gated:** `--condition D,G --split heldout --attempts 5 --catalog <lean> --max-usd 0.35`.
   - The decision rule is unchanged from "Measurement": at least 15 points more held-out trap accuracy, control accuracy within 2 points, guard ms ≤ 5, LLM tokens per solved task rising by at most 25%.
4. **Both catalog results are reported:** the full catalog (ceiling) and the lean catalog (whatever happens).

**Errata for the full catalog run:** the full catalog's `orders.currency_code` description lists JPY, which isn't in the data, and `stores.country` says "two-letter code" when it holds country names. It is left unchanged, because it is what the recorded run used. The lean catalog's descriptions are accurate.

**Held-out budget amendment (2026-12-12, before the held-out run).** The lean dev run cost about $0.003 per attempt, so step 3 at 5 attempts would have cost about $0.64. Step 3 therefore runs with `--attempts 3 --max-usd 0.45`. The decision rule itself is unchanged.
