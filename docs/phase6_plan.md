# Phase 6 plan: benchmark, demo, write-up

Follows docs/PLAN.md Phase 6: "public repo, one-command benchmark versus plain DuckDB on the agent workload; five-minute demo (multiple Claude agents, dedup, budgets, scorecard, branches); write-up: market, gap, your touches, numbers, honest limits. Done: repo, demo and post published and linked from portfolio." Written 2026-11-18.

## 1. Headline numbers with variance (paid, needs approval)

Every agent result so far is 1 seed (the 10-attempt runs). Before anything is published, re-run the core comparison with enough seeds to report a mean and spread:
- Conditions A (no reuse), B (cache), D (cache + derivation). Haiku, `--attempts 10`, 3 seeds, the `open` + `heldout` splits (20 tasks).
- 20 tasks x 10 attempts x 3 conditions x 3 seeds = 1,800 agent runs at the measured ~$0.0011 each, about **$2.00**. Cap `--max-usd 2.5`. Total project spend would be about $3.2 of the $5 limit.
- S is not re-run: its held-out result stands, and re-testing steering needs a fresh task set (DECISIONS.md).

## 2. Baseline vs plain DuckDB (free)

PLAN.md asks for "versus plain DuckDB". Condition A is AgentEngine with reuse off, so it differs from plain DuckDB only by engine overhead: safety check, fingerprint, explain, logging. Measure that overhead directly by running every logged SQL statement through raw DuckDB and through AgentEngine (cache off), cold and warm, 5 repeats each. Report the median and p90 added milliseconds per query. Then the A-vs-B-vs-D results are honestly "vs plain DuckDB plus the measured overhead".

## 3. One-command reproduction (free unless a key is given)

`uv run python -m ukaidb.bench reproduce [--paid --max-usd N]`:
- verify the dataset checksums (data/raw/SHA256SUMS; print download instructions if missing), build data/real.duckdb and the ground truth
- run the free studies: replay (derivation rules), engine-replay, layout, branchbench (quick), overhead
- with `--paid` and a key: the headline A/B/D run
- write a fresh `docs/reproduced.md`; never overwrite docs/results.md

## 4. Demo (terminal, free plus about $0.05)

`ukai demo` is a scripted, narrated terminal run of about 3-5 minutes that the user screen-records:
1. Four Claude agents run the same open question concurrently. The live log shows exact hits, derived answers and deduped in-flight queries.
2. One agent's runaway cross join is killed at its wall-time budget while the others keep running (session-scoped interrupt).
3. The scorecard's cost warnings, shown once on a deliberately bad query.
4. An agent cleans data in a pool, compares and diffs it, and merges; then a merge conflict and rebase.
5. A final tally: queries, reuse, rows saved, $.

No web UI. PLAN.md's optional Streamlit page would be a new dependency and is skipped unless the user asks.

## 5. Write-up (free)

- `README.md`: what it is, the 60-second quickstart (`uv sync`, `ukai lake init`, `ukai mcp`, Claude Code/Desktop config snippet), architecture diagram, the results table, honest limits, citations.
- `docs/WRITEUP.md`, the post draft:
  - the problem (agentic speculation, CIDR 2026)
  - what Phase 2 found: no redundancy at 1 attempt, plenty at 10
  - what we borrowed and from whom (RESEARCH.md)
  - the numbers, all traceable to docs/results.md commands
  - the negative results, kept as first-class: scorecard steering, filter/roll-up derivation, sorted layout, shared scans
  - limits
- Every number in the write-up must appear in docs/results.md with its command; the lead checks this line by line before publishing.

## 6. Repo hygiene (free)

- LICENSE (user's choice), `.github/workflows/ci.yml` (uv, pytest without the real_data marker, ruff), CHANGELOG-style phase summary.
- A secret scan before any push: `git grep` for key patterns plus a check that transcripts contain no keys or emails.
- CLAUDE.md stays under 60 lines.

## Out of scope for me (user actions)

- Creating the public GitHub repo and pushing (outward-facing): I prepare everything, and the user runs or approves the push.
- Recording the demo video and publishing the post: the user does these.

## Done

- docs/results.md has the 3-seed headline table (mean ± stdev) and the overhead table.
- `reproduce` runs end to end from a clean clone, free mode in CI-like conditions.
- `ukai demo` runs.
- README and WRITEUP are complete, with every number traced.
- The user has the repo, video and post ready to publish.
