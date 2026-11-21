"""`ukai demo`: a narrated terminal walkthrough for a screen recording.

Five acts on a throwaway copy of a lake (the lake you point it at is never written):
  1. shared reuse   four agents, one open question, one engine (real Claude, or SIMULATED offline)
  2. budget kill    a runaway query is killed at its wall-time budget; a neighbour finishes
  3. scorecard      the cost warnings of one deliberately bad query
  4. pools          clean up in a pool, compare, diff, merge; then a merge conflict and a rebase
  5. tally          queries, reuse, rows scanned vs a no-reuse estimate, LLM tokens and dollars
  6. provenance     what did act 4's first merge affect? (stale and pinned queries, from the logs)

Acts 2 to 4 make no LLM calls. Every number printed comes from the engine's own results and log.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pyarrow.compute as pc

from ukaidb import _name
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.scorecard import WARNING_HINTS
from ukaidb.engine.session import Budget

MODEL = "claude-haiku-5-5"
TASK_ID = "O10"  # converges on near-identical SQL in the logs, so reuse is visible
N_AGENTS = 6
RUNAWAY = (
    "SELECT count(*) AS n FROM range(1000000000) a, range(1000000000) b "
    "WHERE (a.range + b.range) % 1000003 = -1"
)
RUNAWAY_WALL_MS = 1500
# a cross join of two filtered sides, kept bounded by LIMIT; the planner still flags it
BAD_QUERY = (
    "SELECT a.pickup_at AS a_pickup, b.pickup_at AS b_pickup "
    "FROM (SELECT pickup_at FROM taxi WHERE total_amount > 150) a, "
    "(SELECT pickup_at FROM taxi WHERE total_amount > 150) b LIMIT 20"
)
DIRTY_ROWS = 2500  # imported into the demo copy only when the lake has no negative totals
NEG = "total_amount < 0"
POOL_A_WHERE = "trip_distance > 100"
POOL_B_WHERE = "trip_distance <= 100 AND passenger_count = 0"  # disjoint from pool a
_REUSED = ("cache_hit", "derived", "deduped")


class Out:
    """Thread-safe printer with optional ANSI colour and a pace multiplier for pauses."""

    CODES = {"dim": "2", "bold": "1", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}

    def __init__(self, stream=None, pace: float = 1.0, color: bool | None = None) -> None:
        self.stream = stream or sys.stdout
        self.pace = pace
        isatty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.color = (isatty and "NO_COLOR" not in os.environ) if color is None else color
        self._mu = threading.Lock()
        self.beat = 0.0

    def c(self, style: str, text: str) -> str:
        return f"\033[{self.CODES[style]}m{text}\033[0m" if self.color else text

    def line(self, text: str = "") -> None:
        with self._mu:
            print(text, file=self.stream, flush=True)

    def pause(self, seconds: float) -> None:
        if self.pace > 0 and seconds > 0:
            time.sleep(seconds * self.pace)

    def heading(self, n: int, title: str, note: str = "") -> None:
        self.pause(3.0)
        self.line()
        self.line(self.c("bold", f"=== Act {n}: {title} ") + self.c("bold", "=" * 8))
        if note:
            self.line(self.c("dim", note))
        self.beat = {3: 3.0, 4: 3.0, 5: 1.5}.get(n, 0.0)  # read-time after each event line
        self.pause(4.0)

    def event(self, who: str, what: str, detail: str, style: str = "") -> None:
        tag = self.c(style, what.ljust(18)) if style else what.ljust(18)
        self.line(f"  {who.ljust(11)} {tag} {detail}")
        self.pause(self.beat)

    def takeaway(self, text: str) -> None:
        self.pause(2.0)
        self.line(self.c("cyan", f"  -> {text}"))
        self.pause(6.0)


def _n(x: float | int | None) -> str:
    return "n/a" if x is None else f"{int(round(x)):,}"


def _short(sql: str, n: int = 62) -> str:
    sql = " ".join(sql.split())
    return sql if len(sql) <= n else sql[: n - 3] + "..."


_STYLE = {
    "executed": "green",
    "cache_hit": "cyan",
    "derived": "cyan",
    "deduped": "cyan",
    "killed_wall_time": "red",
    "merge_conflict": "red",
}


def _scan(res) -> tuple[int, str]:
    """Rows scanned by this call and a marker: the backend's actual count (0 is a real value:
    file statistics can prune everything); the planner estimate, marked ~, only when the
    backend reports no count at all."""
    if res.outcome != "executed":
        return 0, ""
    if res.actual_scan_rows is not None:
        return int(res.actual_scan_rows), ""
    return int(res.est_scan_rows or 0), "~"


class EventEngine:
    """Delegates to an AgentEngine and prints one line per query outcome in run()."""

    def __init__(self, engine, out: Out, label: str, think_s: float = 0.0) -> None:
        self._e, self._out, self.label, self._think = engine, out, label, think_s

    def __getattr__(self, name: str):
        return getattr(self._e, name)

    def run(self, session, sql, *a, **kw):
        self._out.pause(self._think)  # SIMULATED agents only: stands in for model latency
        try:
            res = self._e.run(session, sql, *a, **kw)
        except UkaiError as e:
            self._out.event(self.label, e.code, _short(sql), "red")
            raise
        n, mark = _scan(res)
        saved = ""
        if res.outcome in _REUSED and res.scorecard and res.scorecard.get("est_rows"):
            saved = f" (saved ~{_n(res.scorecard['est_rows'])})"
        self._out.event(
            self.label,
            res.outcome,
            f"scanned {mark}{_n(n)}{saved}  {res.duration_ms:.0f} ms  {_short(sql)}",
            _STYLE.get(res.outcome, ""),
        )
        return res


def _scalar(engine, sql: str, pool_id: str | None = None) -> Any:
    s = engine.session("demo-count", pool_id=pool_id)
    try:
        return engine.run(s, sql).table.column(0)[0].as_py()
    finally:
        engine.close_session(s)


def _count(engine, where: str | None = None, pool_id: str | None = None) -> int:
    sql = "SELECT count(*) AS n FROM taxi" + (f" WHERE {where}" if where else "")
    return int(_scalar(engine, sql, pool_id))


# ---------- acts ----------


def act_reuse(engine, out: Out, offline: bool, max_usd: float) -> dict[str, Any]:
    from ukaidb.agents.claude_agent import ClaudeAgent, SpendMeter
    from ukaidb.agents.scripted_agent import ScriptedAgent
    from ukaidb.agents.tools import ToolBox
    from ukaidb.bench import harness

    task = next(t for t in harness.load_tasks() if t["id"] == TASK_ID)
    sim = " [SIMULATED: scripted agents, no LLM]" if offline else f" [{MODEL}]"
    out.heading(1, "shared reuse" + sim, f"{N_AGENTS} agents ask the same question on one engine.")
    out.line(f"  question: {task['question']}")
    out.line()
    meter = None if offline else SpendMeter(MODEL, max_usd)
    client = None
    if not offline:
        import anthropic

        client = anthropic.Anthropic(max_retries=5)
    runs: list[Any] = [None] * N_AGENTS

    def work(i: int) -> None:
        label = f"{'sim' if offline else 'haiku'}-{i + 1}"
        eng = EventEngine(engine, out, label, think_s=2.0 if offline else 0.0)
        session = engine.session(label, budget=Budget(max_wall_ms=60_000))
        try:
            out.pause(0.15 * i if offline else 0.0)
            tb = ToolBox(eng, session, task_id=TASK_ID)
            if offline:
                runs[i] = ScriptedAgent(seed=i).solve(task["question"], tb, TASK_ID, task=task)
            else:
                runs[i] = ClaudeAgent(client, model=MODEL, meter=meter).solve(
                    task["question"], tb, TASK_ID
                )
        except Exception as e:  # one agent failing must not stop the demo
            out.event(label, "agent error", f"{type(e).__name__}: {e}"[:80], "red")
        finally:
            engine.close_session(session)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(N_AGENTS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.line()
    done = [r for r in runs if r is not None]
    for i, r in enumerate(runs):
        if r is not None:
            ans = r.answer if not isinstance(r.answer, float) else round(r.answer, 2)
            out.line(f"  agent {i + 1}: stop={r.stop} answer={ans} queries={r.queries}")
    log = [
        r for r in engine.read_log() if str(r.get("agent_id", "")).startswith(("sim-", "haiku-"))
    ]
    counts = {k: sum(1 for r in log if r["outcome"] == k) for k in ("executed", *_REUSED)}
    out.takeaway(
        f"{len(log)} queries from {N_AGENTS} agents: {counts['executed']} executed, "
        f"{counts['cache_hit']} cache_hit, {counts['derived']} derived, "
        f"{counts['deduped']} deduped."
    )
    return {
        "in": sum(r.input_tokens for r in done),
        "out": sum(r.output_tokens for r in done),
        "usd": meter.spent if meter else 0.0,
    }


def act_budget(engine, out: Out) -> None:
    out.heading(
        2, "budget kill", f"Two sessions start together; one has max_wall_ms={RUNAWAY_WALL_MS}."
    )
    bad = engine.session("runaway", budget=Budget(max_wall_ms=RUNAWAY_WALL_MS))
    good = engine.session("analyst")
    out.line(f"  runaway SQL: {_short(RUNAWAY, 90)}")
    out.line()
    aggs = [
        "SELECT count(*) AS trips, round(sum(total_amount)) AS revenue FROM taxi",
        "SELECT payment_type, count(*) AS n FROM taxi GROUP BY payment_type ORDER BY n DESC",
    ]
    result: dict[str, Any] = {}

    def run_bad() -> None:
        t0 = time.perf_counter()
        try:
            engine.run(bad, RUNAWAY)
        except UkaiError as e:
            result["err"] = e
            result["s"] = time.perf_counter() - t0
            out.event(
                "runaway",
                e.code,
                f"after {result['s'] * 1000:.0f} ms (budget {RUNAWAY_WALL_MS} ms) "
                f"retryable={e.retryable}",
                "red",
            )
            if e.hint:
                out.line(f"  {' ' * 11} hint: {e.hint}")

    def run_good() -> None:
        for sql in aggs:
            out.pause(0.4)
            try:
                res = engine.run(good, sql)
            except UkaiError as e:
                out.event("analyst", e.code, _short(sql), "red")
                continue
            n, mark = _scan(res)
            out.event(
                "analyst",
                res.outcome,
                f"scanned {mark}{_n(n)}  {res.duration_ms:.0f} ms  {_short(sql)}",
                _STYLE.get(res.outcome, ""),
            )
            result["good"] = result.get("good", 0) + 1

    ts = [threading.Thread(target=run_bad), threading.Thread(target=run_good)]
    out.event("runaway", "started", "cross join of two 1e9-row ranges", "dim")
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    engine.close_session(bad)
    engine.close_session(good)
    ok = "err" in result and result["err"].code == "killed_wall_time"
    out.takeaway(
        f"runaway {'killed' if ok else 'NOT killed'} at its budget; the other session finished "
        f"{result.get('good', 0)}/{len(aggs)} queries untouched."
    )


def act_scorecard(engine, out: Out) -> None:
    out.heading(3, "scorecard", "One deliberately bad query: a cross join (bounded by LIMIT).")
    s = engine.session("careless")
    out.line(f"  SQL: {_short(BAD_QUERY, 100)}")
    try:
        for attempt in (1, 2):
            res = engine.run(s, BAD_QUERY)
            card = res.scorecard or {}
            warns = ", ".join(card.get("warnings", [])) or "none"
            out.event(
                f"run {attempt}",
                res.outcome,
                f"cost_rank={card.get('cost_rank')} est_rows={_n(card.get('est_rows'))} "
                f"{res.duration_ms:.0f} ms",
                _STYLE.get(res.outcome, ""),
            )
            out.line(f"  {' ' * 11} warnings: {out.c('yellow', warns)}")
            for w in card.get("warnings", []):
                out.line(f"  {' ' * 11}   {w}: {WARNING_HINTS.get(w, '')}")
            out.pause(1.5)
    finally:
        engine.close_session(s)
    out.takeaway("warnings are facts about cost, never about correctness; agents see them too.")


def _setup_dirty(engine, out: Out) -> None:
    """The demo copy has no negative-total trips (an earlier pool merge cleaned the lake):
    import some into the COPY so the cleanup act has something to do."""
    be = engine.backend
    sid = "demo-setup"
    be.open_session(sid)
    try:
        rows = be.execute(sid, f"SELECT * FROM taxi LIMIT {DIRTY_ROWS}").table
    finally:
        be.close_session(sid)
    i = rows.schema.get_field_index("total_amount")
    rows = rows.set_column(i, "total_amount", pc.negate(pc.abs(rows.column(i))))
    engine.append("taxi", rows)
    out.line(
        out.c(
            "dim",
            f"  setup: the lake has no negative totals; importing {rows.num_rows:,} "
            "dirty rows into the demo copy",
        )
    )


def _delete_in_pool(engine, name: str, where: str) -> tuple[str, int]:
    pool = engine.create_pool(name)
    w = engine.session(name, role="writer", pool_id=pool)
    try:
        return pool, engine.pool_delete(w, "taxi", where)
    finally:
        engine.close_session(w)


def act_pools(engine, out: Out) -> dict[str, int]:
    out.heading(4, "pools", "Work on a copy-on-write pool, then merge. No LLM.")
    if _count(engine, NEG) == 0:
        _setup_dirty(engine, out)
    total0 = _count(engine)
    neg0 = _count(engine, NEG)
    out.event("main", "state", f"taxi rows={_n(total0)}  negative totals={_n(neg0)}")
    pool, deleted = _delete_in_pool(engine, "cleanup", NEG)
    out.event("pool", "created", f"{pool}: deleted {_n(deleted)} rows where {NEG}", "green")
    s = engine.session("analyst")
    try:
        cmp = engine.compare(
            s, f"SELECT count(*) AS n FROM taxi WHERE {NEG}", [None, pool]
        ).to_pylist()
    finally:
        engine.close_session(s)
    out.event(
        "compare",
        "negatives",
        "  ".join(f"{'main' if r['pool'] == 'main' else 'pool'}={_n(r['n'])}" for r in cmp),
    )
    d = engine.diff_pool(pool, "taxi")
    out.event(
        "diff", "taxi", f"removed={_n(d['removed'].num_rows)} added={_n(d['added'].num_rows)}"
    )
    engine.merge_pool(pool)
    out.event(
        "merge",
        "merged",
        f"main now has {_n(_count(engine))} rows, {_n(_count(engine, NEG))} negative",
        "green",
    )

    out.line()
    out.line(out.c("dim", "  two pools pinned at the same snapshot of main:"))
    pa_id, na = _delete_in_pool(engine, "pool_a", POOL_A_WHERE)
    pb_id, nb = _delete_in_pool(engine, "pool_b", POOL_B_WHERE)
    out.event("pool a", "created", f"{pa_id}: deleted {_n(na)} rows where {POOL_A_WHERE}")
    out.event("pool b", "created", f"{pb_id}: deleted {_n(nb)} rows where {POOL_B_WHERE}")
    engine.merge_pool(pa_id)
    out.event("pool a", "merged", "main moved on", "green")
    conflict = False
    try:
        engine.merge_pool(pb_id)
    except UkaiError as e:
        conflict = e.code == "merge_conflict"
        out.event("pool b", e.code, "nothing applied; main unchanged", "red")
        if e.hint:
            out.line(f"  {' ' * 11} hint: {e.hint}")
    engine.rebase_pool(pb_id)
    out.event("pool b", "rebased", "re-pinned to current main, delta kept", "green")
    engine.merge_pool(pb_id)
    total1 = _count(engine)
    out.event("pool b", "merged", f"main now has {_n(total1)} rows", "green")
    expected = total0 - deleted - na - nb
    out.takeaway(
        f"final counts: {_n(total0)} -> {_n(total1)} rows "
        f"(-{_n(deleted)} cleanup, -{_n(na)} pool a, -{_n(nb)} pool b; "
        f"{'matches' if total1 == expected else 'MISMATCH vs'} the sum); conflict "
        f"{'caught and resolved by rebase' if conflict else 'NOT raised'}."
    )
    return {"before": total0, "after": total1}


def tally(engine, out: Out, spend: dict[str, Any], offline: bool) -> dict[str, Any]:
    out.heading(5, "tally")
    rows = engine.read_log()
    ok = [r for r in rows if r["outcome"] in ("executed", *_REUSED)]
    reused = [r for r in ok if r["outcome"] in _REUSED]
    scanned = no_reuse = 0
    for r in ok:
        card = json.loads(r["scorecard"]) if r.get("scorecard") else {}
        est = int(card.get("est_rows") or r.get("est_scan_rows") or 0)
        if r["outcome"] == "executed":
            act = r.get("actual_scan_rows")
            cost = int(act) if act is not None else est
            scanned += cost
            no_reuse += cost
        else:
            no_reuse += est
    pct = 100.0 * len(reused) / len(ok) if ok else 0.0
    out.line(
        f"  queries logged     {len(rows)} "
        f"({len(ok)} answered, {len(rows) - len(ok)} killed or rejected)"
    )
    out.line(f"  reuse              {len(reused)} of {len(ok)} answered ({pct:.0f}%)")
    out.line(
        f"  rows scanned       {_n(scanned)} vs {_n(no_reuse)} without reuse "
        "(actual for executed queries; planner estimate for what reused ones would have read)"
    )
    if offline:
        out.line("  LLM tokens / $     0 / $0.0000 (offline: act 1 was SIMULATED, no model called)")
    else:
        out.line(
            f"  LLM tokens / $     {spend['in']:,} in, {spend['out']:,} out / "
            f"${spend['usd']:.4f} ({MODEL})"
        )
    out.takeaway(
        "every query above is one row in the query log; the lake you pointed at was not written."
    )
    return {"queries": len(rows), "reuse_pct": pct, "scanned": scanned, "no_reuse": no_reuse}


def act_provenance(engine, out: Out) -> dict[str, Any]:
    """Act 6: impact of act 4's first merge, straight from the query and event logs. No LLM."""
    out.heading(6, "what did this merge affect?", "Provenance graph over the query and event logs.")
    merges = [e for e in engine.read_events() if e["kind"] == "merge"]
    if not merges:
        out.line("  no merge event found")
        return {}
    ev = merges[0]
    g = engine.provenance()
    imp = g.impact(ev["event_id"])
    tables = sorted({r["table"] for r in g.event_rows(ev["event_id"]) if r.get("table")})
    out.event(
        "merge",
        "event",
        f"{ev['event_id'][:10]} merged pool {ev['pool_id']}: tables {', '.join(tables)}",
        "green",
    )
    out.line(
        f"  {'':11} superseded {len(imp['superseded'])} snapshot(s); "
        f"{imp['unaffected']} answered queries unaffected"
    )
    out.line()
    out.line(
        f"  stale main queries: {len(imp['stale'])} (read the old main, or were served from it)"
    )
    for agent, d in sorted(imp["by_agent"].items()):
        if d["stale"]:
            out.line(f"    {agent.ljust(14)} {len(d['stale'])}")
    out.line(
        f"  pinned pool queries: {len(imp['pinned'])} (stale by design: pools read their base)"
    )
    for agent, d in sorted(imp["by_agent"].items()):
        if d["pinned"]:
            out.line(f"    {agent.ljust(14)} {len(d['pinned'])}")
    if imp["stale"]:
        q = imp["stale"][0]
        why = g.why_invalidated(q)
        out.line()
        out.line(f"  why is {q[:10]} stale?")
        for w in why:
            rows = g.event_rows(w)
            kinds = rows[0]["kind"] if rows else "?"
            out.line(f"    superseded by event {w[:10]} ({kinds})")
    out.takeaway(
        f"{len(imp['stale'])} stale and {len(imp['pinned'])} pinned queries, "
        "found by walking the logs; nothing re-run."
    )
    return {"stale": len(imp["stale"]), "pinned": len(imp["pinned"])}


# ---------- entry ----------


def _credentials() -> bool:
    from ukaidb.bench.__main__ import _anthropic_credentials

    return _anthropic_credentials()


def run_demo(lake: str | Path, *, offline: bool, max_usd: float, pace: float, out: Out) -> int:
    from ukaidb.backend.ducklake import DuckLakeBackend, copy_lake
    from ukaidb.engine.api import AgentEngine

    root = Path(lake)
    if not (root / "meta.ducklake").exists():
        print(f"error: no lake at {root}; run `{_name.CLI} lake init`", file=sys.stderr)
        return 1
    if not offline and not _credentials():
        out.line(
            "No Anthropic credentials (set ANTHROPIC_API_KEY or run `ant auth login`): "
            "running offline. "
            "Act 1 will use SIMULATED scripted agents; pass --offline to silence this."
        )
        offline = True
    tmp = Path(tempfile.mkdtemp(prefix=f"{_name.PACKAGE}-demo-"))
    engine = None
    try:
        t0 = time.perf_counter()
        out.line(
            out.c("bold", f"{_name.PRODUCT} demo") + f"  (working on a temporary copy of {root})"
        )
        copy = copy_lake(root, tmp / "lake")
        engine = AgentEngine(DuckLakeBackend(copy), state_dir=tmp / "state")
        spend = act_reuse(engine, out, offline, max_usd)
        act_budget(engine, out)
        act_scorecard(engine, out)
        act_pools(engine, out)
        tally(engine, out, spend, offline)
        act_provenance(engine, out)
        out.line(out.c("dim", f"  demo wall time {time.perf_counter() - t0:.0f} s"))
        return 0
    finally:
        if engine is not None:
            engine.close()
        shutil.rmtree(tmp, ignore_errors=True)
