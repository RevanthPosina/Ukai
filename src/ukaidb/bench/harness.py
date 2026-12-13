"""Benchmark harness: run agents against AgentEngine under conditions A (no cache), B
(cache + single-flight), S (B + scorecard shown to the agent + one extra system-prompt
line), D (B + derivation) and M (D + the metric tool + one extra system-prompt line), then
report metrics from the query logs.

Layout: <out>/<run_id>/meta.json and <out>/<run_id>/<cond>/seed<k>/{query_log.jsonl,
results/, records.jsonl, seed.json, metric_queries.json[, transcripts.jsonl]}. Everything the
report needs is read back from disk. transcripts.jsonl (opt-in, --save-transcripts) holds one
row per attempt in autopsy's generic JSONL import shape; the report never reads it.
"""

from __future__ import annotations

import json
import math
import random
import statistics
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ukaidb.agents.claude_agent import (
    METRIC_PROMPT_LINE,
    PRICES,
    SCORECARD_PROMPT_LINE,
    SpendMeter,
    cost_usd,
    system_prompt,
)
from ukaidb.agents.tools import ToolBox
from ukaidb.engine.api import AgentEngine
from ukaidb.engine.guards import Catalog
from ukaidb.engine.metrics import MetricDefs
from ukaidb.engine.semantic import SemanticModel
from ukaidb.engine.session import Budget

BENCH_DIR = Path(__file__).parent
TASKS_PATH = BENCH_DIR / "tasks.json"
METRICS_PATH = BENCH_DIR / "metrics.json"

# cost-estimate assumptions (no API calls are made to produce an estimate)
EST_TURNS = 8
EST_IN_BASE = 2500
EST_IN_PER_TURN = 600
EST_OUT_PER_TURN = 300

REAL_AGENTS = ("claude", "ollama")


@dataclass(frozen=True)
class ConditionSpec:
    cache: bool
    scorecard: bool  # ToolBox shows the engine scorecard to the agent
    system_extra: str | None  # appended to the system prompt; None keeps it byte-identical
    derive: bool = False  # derivation cache (Phase 4); off keeps A/B/S comparable to Phase 2-3
    metrics: bool = False  # ToolBox offers the `metric` tool (Phase 9)
    guards: bool = False  # engine runs the semantic guards and shows checks (Phase 10)
    semantic: bool = False  # ToolBox offers query_metrics and explain_answer (Phase 11)


CONDITIONS: dict[str, ConditionSpec] = {
    "A": ConditionSpec(cache=False, scorecard=False, system_extra=None),
    "B": ConditionSpec(cache=True, scorecard=False, system_extra=None),
    "S": ConditionSpec(cache=True, scorecard=True, system_extra=SCORECARD_PROMPT_LINE),
    "D": ConditionSpec(cache=True, scorecard=False, system_extra=None, derive=True),
    "M": ConditionSpec(
        cache=True, scorecard=False, system_extra=METRIC_PROMPT_LINE, derive=True, metrics=True
    ),
    "G": ConditionSpec(cache=True, scorecard=False, system_extra=None, derive=True, guards=True),
    "L": ConditionSpec(
        cache=True, scorecard=False, system_extra=None, derive=True, guards=True, semantic=True
    ),
}

EngineFactory = Callable[[Path, bool], AgentEngine]  # (state_dir, cache_enabled)
CheckFn = Callable[[dict, Any], Any]  # -> object with .correct, .reason


# ---------- tasks ----------


def load_tasks(path: str | Path | None = None) -> list[dict]:
    return json.loads(Path(path or TASKS_PATH).read_text())


def select_tasks(tasks: list[dict], split: str, max_tasks: int | None = None) -> list[dict]:
    out = [t for t in tasks if split == "all" or t["split"] == split]
    return out[:max_tasks] if max_tasks else out


# ---------- cost estimate ----------


def estimate_cost(
    model: str, n_tasks: int, seeds: int, n_conditions: int, attempts: int = 1
) -> dict[str, float | int | str]:
    in_tok = sum(EST_IN_BASE + EST_IN_PER_TURN * t for t in range(1, EST_TURNS + 1))
    out_tok = EST_OUT_PER_TURN * EST_TURNS
    runs = n_tasks * seeds * n_conditions * attempts
    return {
        "model": model,
        "agent_runs": runs,
        "input_tokens": in_tok * runs,
        "output_tokens": out_tok * runs,
        "usd": cost_usd(model, in_tok * runs, out_tok * runs),
    }


def estimate_text(
    n_tasks: int,
    seeds: int,
    conditions: list[str],
    model: str | None,
    attempts: int = 1,
) -> str:
    models = [model] if model else sorted(PRICES)
    lines = [
        "Cost estimate (no API calls made).",
        f"Assumptions per agent run: {EST_TURNS} turns; input tokens per turn = "
        f"{EST_IN_BASE} + {EST_IN_PER_TURN}*turn; output {EST_OUT_PER_TURN} tokens per turn; "
        "no prompt caching; list prices below ($ per million tokens in/out).",
        f"Runs = {n_tasks} tasks x {seeds} seeds x {len(conditions)} conditions "
        f"({','.join(conditions)})"
        + (f" x {attempts} attempts" if attempts > 1 else "")
        + f" = {n_tasks * seeds * len(conditions) * attempts}.",
    ]
    for m in models:
        e = estimate_cost(m, n_tasks, seeds, len(conditions), attempts)
        pin, pout = PRICES[m]
        lines.append(
            f"  {m} (${pin}/${pout}): {e['input_tokens']:,} in + {e['output_tokens']:,} out "
            f"tokens = ${e['usd']:.2f}"
        )
    return "\n".join(lines)


# ---------- running ----------


@dataclass
class TaskRecord:
    task_id: str
    seed: int
    condition: str
    agent_id: str
    answer: Any
    submitted: bool
    stop: str
    turns: int
    input_tokens: int
    output_tokens: int
    queries: int
    error: str | None
    wall_s: float
    skipped: bool = False
    attempt: int = 0
    receipt: dict | None = None  # ToolBox.receipt(), when a catalog is in play (Phase 10)


def _call_solve(agent: Any, task: dict, toolbox: ToolBox) -> Any:
    kw = {"task": task} if getattr(agent, "simulated", False) else {}
    return agent.solve(task["question"], toolbox, task["id"], **kw)


def run_seed(
    tasks: list[dict],
    engine: AgentEngine,
    agent_factory: Callable[[], Any],
    *,
    condition: str,
    seed: int,
    workers: int,
    seed_dir: Path,
    meter: SpendMeter | None = None,
    row_cap: int = 50,
    max_wall_ms: int | None = None,
    attempts: int = 1,
    scorecard: bool = False,
    system_extra: str | None = None,
    metric_defs: MetricDefs | None = None,
    save_transcripts: bool = False,
    check: CheckFn | None = None,
    catalog: Catalog | None = None,
    semantic: SemanticModel | None = None,
) -> list[TaskRecord]:
    """Run all tasks for one seed on one shared engine with `workers` threads. Each task runs
    `attempts` times concurrently (parallel attempts on the same task share the engine).
    With `save_transcripts`, also write transcripts.jsonl, grading each attempt with `check`
    (default: the bench checker)."""
    order = [(t, i) for t in tasks for i in range(attempts)]
    random.Random(seed).shuffle(order)  # same order for A and B at a given seed
    records: list[TaskRecord] = []
    metric_ids: list[str] = []
    transcripts: list[dict] = []
    mu = threading.Lock()

    def work(pair: tuple[dict, int]) -> None:
        task, attempt = pair
        tb: ToolBox | None = None
        r: Any = None
        agent_id = f"{condition}-s{seed}-{task['id']}" + (f"-a{attempt}" if attempts > 1 else "")
        if meter is not None and meter.exceeded:
            rec = TaskRecord(
                task["id"],
                seed,
                condition,
                agent_id,
                None,
                False,
                "budget",
                0,
                0,
                0,
                0,
                "skipped: spend cap reached",
                0.0,
                skipped=True,
                attempt=attempt,
            )
        else:
            t0 = time.perf_counter()
            session = engine.session(agent_id, budget=Budget(max_wall_ms=max_wall_ms))
            try:
                tb = ToolBox(
                    engine,
                    session,
                    row_cap=row_cap,
                    task_id=task["id"],
                    scorecard=scorecard,
                    metrics=metric_defs,
                    catalog=catalog,
                    semantic=semantic,
                )
                agent = agent_factory()
                if system_extra and hasattr(agent, "system_extra"):
                    agent.system_extra = system_extra  # real agents; scripted has no prompt
                r = _call_solve(agent, task, tb)
                rec = TaskRecord(
                    task["id"],
                    seed,
                    condition,
                    agent_id,
                    r.answer,
                    r.submitted,
                    r.stop,
                    r.turns,
                    r.input_tokens,
                    r.output_tokens,
                    r.queries,
                    r.error,
                    time.perf_counter() - t0,
                    attempt=attempt,
                    receipt=tb.receipt() if catalog is not None else None,
                )
            except Exception as e:
                rec = TaskRecord(
                    task["id"],
                    seed,
                    condition,
                    agent_id,
                    None,
                    False,
                    "error",
                    0,
                    0,
                    0,
                    0,
                    f"{type(e).__name__}: {e}",
                    time.perf_counter() - t0,
                    attempt=attempt,
                    receipt=tb.receipt() if catalog is not None and tb is not None else None,
                )
            finally:
                engine.close_session(session)
        row = (
            transcript_row(rec, task, r, check or default_check)
            if save_transcripts and not rec.skipped
            else None
        )
        with mu:
            records.append(rec)
            if tb is not None:
                metric_ids.extend(tb.metric_query_ids)
            if row is not None:
                transcripts.append(row)

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        list(ex.map(work, order))
    wall = time.perf_counter() - t0
    seed_dir.mkdir(parents=True, exist_ok=True)
    with open(seed_dir / "records.jsonl", "w") as f:
        for r in sorted(records, key=lambda r: (r.task_id, r.attempt)):
            f.write(json.dumps(asdict(r), default=str) + "\n")
    (seed_dir / "metric_queries.json").write_text(json.dumps(sorted(metric_ids)))
    if save_transcripts:
        with open(seed_dir / "transcripts.jsonl", "w") as f:
            for row in sorted(transcripts, key=lambda t: t["id"]):
                f.write(json.dumps(row, default=str) + "\n")
    (seed_dir / "seed.json").write_text(
        json.dumps({"wall_s": wall, "tasks": len(tasks), "attempts": attempts})
    )
    return records


def transcript_row(rec: TaskRecord, task: dict, run: Any, check: CheckFn) -> dict[str, Any]:
    """One attempt in autopsy's generic JSONL import shape: messages + task_id + passed.
    `passed` is None (and outcome empty) when the checker cannot grade the task."""
    passed: bool | None
    if not rec.submitted:
        passed, why = False, rec.error or f"not submitted ({rec.stop})"
    else:
        try:
            v = check(task, rec.answer)
            passed, why = bool(v.correct), str(v.reason)
        except Exception as e:  # e.g. a --tasks override with no ground truth
            passed, why = None, f"checker error: {type(e).__name__}: {e}"
    model = getattr(run, "model", None) if run is not None else None
    cost = _llm_cost(model, rec.input_tokens, rec.output_tokens) if model else None
    return {
        "id": rec.agent_id,
        "task_id": rec.task_id,
        "model": model or ("scripted" if getattr(run, "simulated", False) else "unknown"),
        "agent": f"ukaidb-bench:{rec.condition}",
        "passed": passed,
        "outcome": "" if passed is None else ("pass" if passed else "fail"),
        "grader_evidence": why,
        "duration_ms": int(rec.wall_s * 1000),
        "tokens_in": rec.input_tokens,
        "tokens_out": rec.output_tokens,
        "cost_usd": cost or 0.0,
        "metadata": {
            "condition": rec.condition,
            "seed": rec.seed,
            "attempt": rec.attempt,
            "stop": rec.stop,
            "queries": rec.queries,
            "turns": rec.turns,
            "answer": rec.answer,
            "simulated": bool(getattr(run, "simulated", False)),
        },
        "messages": list(getattr(run, "transcript", None) or []),
    }


def run_benchmark(
    tasks: list[dict],
    *,
    agent_kind: str,
    model: str | None,
    conditions: Iterable[str],
    seeds: int,
    workers: int,
    out_dir: str | Path,
    engine_factory: EngineFactory,
    agent_factory: Callable[[int], Callable[[], Any]],
    run_id: str | None = None,
    meter: SpendMeter | None = None,
    row_cap: int = 50,
    max_wall_ms: int | None = None,
    extra_meta: dict | None = None,
    attempts: int = 1,
    metric_defs: MetricDefs | None = None,
    save_transcripts: bool = False,
    check: CheckFn | None = None,
    catalog: Catalog | None = None,
    semantic: SemanticModel | None = None,
) -> Path:
    """`semantic` (Phase 11) goes to the ToolBox of conditions with semantic=True and is
    required by them. `catalog` (Phase 10) goes to every condition's ToolBox; conditions with
    guards=True also turn the engine's guards on and require it. `save_transcripts` writes per-seed
    transcripts.jsonl graded with `check` (default: the bench checker). `metric_defs`
    overrides the definitions for conditions with metrics=True;
    by default bench/metrics.json is loaded against each such condition's own engine."""
    conditions = list(conditions)
    unknown = [c for c in conditions if c not in CONDITIONS]
    if unknown:
        raise ValueError(f"unknown conditions {unknown}; known: {sorted(CONDITIONS)}")
    needs = [c for c in conditions if CONDITIONS[c].semantic]
    if needs and semantic is None:
        raise ValueError(
            f"conditions {needs} use the semantic layer and need a model (pass semantic=...)"
        )
    needs = [c for c in conditions if CONDITIONS[c].guards]
    if needs and catalog is None:
        raise ValueError(f"conditions {needs} use guards and need a catalog (pass catalog=...)")
    run_id = run_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    run_dir = Path(out_dir) / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "agent": agent_kind,
        "model": model,
        "simulated": agent_kind not in REAL_AGENTS,
        "conditions": conditions,
        "seeds": seeds,
        "attempts": attempts,
        "workers": workers,
        "task_ids": [t["id"] for t in tasks],
        "max_wall_ms": max_wall_ms,
        "prompts": {c: system_prompt(CONDITIONS[c].system_extra) for c in conditions},
        "scorecard_shown": {c: CONDITIONS[c].scorecard for c in conditions},
        "derive": {c: CONDITIONS[c].derive for c in conditions},
        "metrics_shown": {c: CONDITIONS[c].metrics for c in conditions},
        "guards": {c: CONDITIONS[c].guards for c in conditions},
        "catalog_hash": catalog.hash if catalog is not None else None,
        "semantic": {c: CONDITIONS[c].semantic for c in conditions},
        "semantic_hash": semantic.hash if semantic is not None else None,
        "transcripts": save_transcripts,
        "created": time.time(),
        **(extra_meta or {}),
    }
    (run_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    for cond in conditions:
        for k in range(seeds):
            seed_dir = run_dir / cond / f"seed{k}"
            seed_dir.mkdir(parents=True, exist_ok=True)
            spec = CONDITIONS[cond]
            engine = engine_factory(seed_dir, spec.cache)
            engine.derive_enabled = spec.derive
            if spec.guards:
                engine.guards = catalog
            try:
                defs = None
                if spec.metrics:
                    defs = metric_defs or MetricDefs.load(METRICS_PATH, engine=engine)
                run_seed(
                    tasks,
                    engine,
                    agent_factory(k),
                    condition=cond,
                    seed=k,
                    workers=workers,
                    seed_dir=seed_dir,
                    meter=meter,
                    row_cap=row_cap,
                    max_wall_ms=max_wall_ms,
                    attempts=attempts,
                    scorecard=spec.scorecard,
                    system_extra=spec.system_extra,
                    metric_defs=defs,
                    save_transcripts=save_transcripts,
                    check=check,
                    catalog=catalog,
                    semantic=semantic if spec.semantic else None,
                )
            finally:
                engine.close()
    if meter is not None:
        meta["spent_usd"] = meter.spent
        (run_dir / "meta.json").write_text(json.dumps(meta, indent=2))
    return run_dir


# ---------- report ----------


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _pct(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    return sorted_vals[max(0, math.ceil(q * len(sorted_vals)) - 1)]


def _dup_pct(rows: list[dict], key: str) -> float | None:
    seen: set[str] = set()
    n = dup = 0
    for r in rows:
        v = r.get(key)
        if v is None:
            continue
        n += 1
        if v in seen:
            dup += 1
        seen.add(v)
    return 100.0 * dup / n if n else None


_OK = ("executed", "cache_hit", "deduped", "derived")  # outcomes that returned a result


def warning_metrics(log: list[dict]) -> dict[str, float | None]:
    """Warning stats from the logged scorecards (any condition). Rows without a scorecard
    (older logs, errors) are ignored."""
    by_agent: dict[str, list[int]] = {}
    for r in log:
        raw = r.get("scorecard")
        if r.get("outcome") not in _OK or not raw:
            continue
        try:
            n = len(json.loads(raw)["warnings"])
        except (ValueError, KeyError, TypeError):
            continue
        by_agent.setdefault(str(r.get("agent_id")), []).append(n)
    counts = [n for seq in by_agent.values() for n in seq]
    pairs = [(a, b) for seq in by_agent.values() for a, b in zip(seq, seq[1:], strict=False) if a]
    return {
        "warnings_per_query": sum(counts) / len(counts) if counts else None,
        "warned_query_pct": 100.0 * sum(n > 0 for n in counts) / len(counts) if counts else None,
        "warned_then_cleaner_pct": (
            100.0 * sum(b < a for a, b in pairs) / len(pairs) if pairs else None
        ),
    }


def _llm_cost(model: str, tin: int, tout: int) -> float | None:
    if model.startswith("ollama:"):
        return 0.0  # local model: free
    return cost_usd(model, tin, tout) if model in PRICES else None


def cross_task_reuse_pct(log: list[dict]) -> float | None:
    """Of the rows served by reuse (cache_hit, deduped, derived), the % whose served_from row
    was logged for a different task_id. Rows whose source is not in the log are skipped."""
    by_id = {r["query_id"]: r for r in log if r.get("query_id")}
    n = cross = 0
    for r in log:
        if r.get("outcome") not in ("cache_hit", "deduped", "derived"):
            continue
        src = by_id.get(r.get("served_from") or "")
        if src is None:
            continue
        n += 1
        cross += src.get("task_id") != r.get("task_id")
    return 100.0 * cross / n if n else None


def metric_usage(log: list[dict], metric_ids: set[str], n_attempts: int) -> dict[str, float | None]:
    """metric_adoption_pct: % of attempts with at least one logged metric query.
    metric_query_pct: % of logged queries issued through the metric tool."""
    agents = {str(r.get("agent_id")) for r in log if r.get("query_id") in metric_ids}
    return {
        "metric_adoption_pct": 100.0 * len(agents) / n_attempts if n_attempts else None,
        "metric_query_pct": (
            100.0 * sum(r.get("query_id") in metric_ids for r in log) / len(log) if log else None
        ),
    }


def _rate(num: int, den: int) -> float | None:
    return 100.0 * num / den if den else None


def trap_metrics(graded: list[tuple[dict, bool]], tasks_by_id: dict[str, dict]) -> dict[str, Any]:
    """Attempt-level accuracy on trap tasks vs controls (tasks with a `trap` field; trap
    "none" marks a control). All None when no task carries a `trap` field."""
    none: dict[str, Any] = {
        "trap_accuracy_pct": None,
        "control_accuracy_pct": None,
        "trap_accuracy_by_trap": None,
    }
    if not any("trap" in t for t in tasks_by_id.values()):
        return none
    t_n = t_ok = c_n = c_ok = 0
    by: dict[str, list[int]] = {}
    for r, ok in graded:
        trap = tasks_by_id.get(r["task_id"], {}).get("trap")
        if trap is None:
            continue
        if trap == "none":
            c_n += 1
            c_ok += ok
        else:
            t_n += 1
            t_ok += ok
            n_ok = by.setdefault(trap, [0, 0])
            n_ok[0] += 1
            n_ok[1] += ok
    return {
        "trap_accuracy_pct": _rate(t_ok, t_n),
        "control_accuracy_pct": _rate(c_ok, c_n),
        "trap_accuracy_by_trap": {k: 100.0 * v[1] / v[0] for k, v in sorted(by.items())} or None,
    }


def guard_metrics(graded: list[tuple[dict, bool]], log: list[dict]) -> dict[str, float | None]:
    """Attempt-level guard rates, joining attempts to log rows by agent_id. All None when no
    log row carries checks (guards off)."""
    if not any(r.get("checks") is not None for r in log):
        return {
            "guard_false_alarm_pct": None,
            "guard_flagged_wrong_pct": None,
            "guard_ms_median": None,
        }
    flagged: set[str] = set()
    for r in log:
        try:
            if json.loads(r.get("checks") or "[]"):
                flagged.add(str(r.get("agent_id")))
        except (ValueError, TypeError):
            continue
    right = [r for r, ok in graded if ok]
    wrong = [r for r, ok in graded if not ok]
    ms = [r["guard_ms"] for r in log if r.get("guard_ms") is not None]
    return {
        "guard_false_alarm_pct": _rate(sum(r["agent_id"] in flagged for r in right), len(right)),
        "guard_flagged_wrong_pct": _rate(sum(r["agent_id"] in flagged for r in wrong), len(wrong)),
        "guard_ms_median": statistics.median(ms) if ms else None,
    }


def semantic_usage(
    log: list[dict], attempt_ids: set[str], enabled: bool
) -> dict[str, float | None]:
    """semantic_adoption_pct: % of attempts with at least one successful query_metrics call (a
    log row annotated kind=semantic that returned a result). semantic_only_pct: % of attempts
    that used query_metrics and issued no other logged query (no run_query). Both None when the
    condition has no semantic layer."""
    if not enabled:
        return {"semantic_adoption_pct": None, "semantic_only_pct": None}
    used: set[str] = set()
    raw: set[str] = set()
    for r in log:
        agent = str(r.get("agent_id"))
        sem = False
        if r.get("annotation"):
            try:
                sem = json.loads(r["annotation"]).get("kind") == "semantic"
            except (ValueError, TypeError, AttributeError):
                sem = False
        if not sem:
            raw.add(agent)
        elif r.get("outcome") in _OK:
            used.add(agent)
    used &= attempt_ids
    n = len(attempt_ids)
    return {
        "semantic_adoption_pct": _rate(len(used), n),
        "semantic_only_pct": _rate(len(used - raw), n),
    }


def seed_metrics(
    seed_dir: Path,
    tasks_by_id: dict[str, dict],
    check: CheckFn,
    model: str | None,
    semantic: bool = False,
) -> dict[str, Any]:
    log = _read_jsonl(seed_dir / "query_log.jsonl")
    mq_path = seed_dir / "metric_queries.json"
    metric_ids = set(json.loads(mq_path.read_text())) if mq_path.exists() else set()
    recs = _read_jsonl(seed_dir / "records.jsonl")
    info_path = seed_dir / "seed.json"
    info = json.loads(info_path.read_text()) if info_path.exists() else {}
    attempted = [r for r in recs if not r["skipped"]]
    multi = any(r.get("attempt", 0) > 0 for r in recs)
    verdicts: dict[str, dict] = {}
    n_correct = 0
    graded: list[tuple[dict, bool]] = []
    for r in attempted:
        ok, why = False, "no answer submitted"
        if r["submitted"]:
            try:
                res = check(tasks_by_id[r["task_id"]], r["answer"])
                ok, why = bool(res.correct), str(res.reason)
            except Exception as e:  # a malformed answer is wrong, not a crash
                ok, why = False, f"checker error: {type(e).__name__}: {e}"
        n_correct += ok
        graded.append((r, bool(ok)))
        prev = verdicts.get(r["task_id"])
        if prev is None or (ok and not prev["correct"]):
            verdicts[r["task_id"]] = {"correct": ok, "reason": why}
    solved = sum(v["correct"] for v in verdicts.values())
    n_att = len(attempted)  # attempted records (one per attempt)
    n_tasks = len(verdicts) if multi else n_att  # distinct tasks attempted
    executed = [r for r in log if r.get("outcome") == "executed"]
    scan = sum(r.get("actual_scan_rows") or 0 for r in executed)
    ok_rows = [r for r in log if r.get("outcome") in _OK]
    reused = sum(r["outcome"] in ("cache_hit", "deduped", "derived") for r in ok_rows)
    n_derived = sum(r["outcome"] == "derived" for r in ok_rows)
    errs = sorted(
        abs(r["est_scan_rows"] - r["actual_scan_rows"]) / max(r["actual_scan_rows"], 1)
        for r in executed
        if r.get("est_scan_rows") is not None and r.get("actual_scan_rows") is not None
    )
    tin = sum(r["input_tokens"] for r in attempted)
    tout = sum(r["output_tokens"] for r in attempted)
    turns = sum(r["turns"] for r in attempted)
    llm = model is not None
    m: dict[str, Any] = {
        "tasks_solved": solved,
        "tasks_attempted": n_tasks,
        "solve_rate": solved / n_tasks if n_tasks else None,
        "scan_rows_total": scan,
        "scan_rows_per_task": scan / n_att if n_att else None,
        "queries_per_task": len(log) / n_att if n_att else None,
        "duplicate_query_pct": _dup_pct(log, "fp_exact"),
        "shape_duplicate_pct": _dup_pct(log, "fp_shape"),
        "cache_hit_rate": reused / len(ok_rows) if ok_rows else None,
        "derived_rate": n_derived / len(ok_rows) if ok_rows else None,
        "wall_s": info.get("wall_s"),
        "est_error_median": statistics.median(errs) if errs else None,
        "est_error_p90": _pct(errs, 0.9),
        "cross_task_reuse_pct": cross_task_reuse_pct(log),
        **metric_usage(log, metric_ids, n_att),
        **warning_metrics(log),
        **trap_metrics(graded, tasks_by_id),
        **guard_metrics(graded, log),
        **semantic_usage(log, {str(r["agent_id"]) for r in attempted}, semantic),
    }
    if multi:
        m["attempt_success_pct"] = 100.0 * n_correct / n_att if n_att else None
    if llm:
        m.update(
            llm_input_tokens=tin,
            llm_output_tokens=tout,
            llm_input_tokens_per_solved=tin / solved if solved else None,
            llm_output_tokens_per_solved=tout / solved if solved else None,
            llm_turns_per_solved=turns / solved if solved else None,
            llm_cost_usd=_llm_cost(model, tin, tout),
        )
    m["per_task"] = verdicts
    return m


def _vals(per_seed: list[dict], key: str, trap: str) -> list[float]:
    return [s[key][trap] for s in per_seed if (s.get(key) or {}).get(trap) is not None]


def _agg(per_seed: list[dict]) -> tuple[dict, dict]:
    mean: dict[str, float | None] = {}
    sd: dict[str, float | None] = {}
    for k in per_seed[0]:
        if k == "per_task":
            continue
        if k == "trap_accuracy_by_trap":
            traps = sorted({t for s in per_seed for t in (s.get(k) or {})})
            mean[k] = {
                t: statistics.fmean(x) for t in traps if (x := _vals(per_seed, k, t))
            } or None
            sd[k] = {
                t: statistics.stdev(x) if len(x) > 1 else 0.0
                for t in traps
                if (x := _vals(per_seed, k, t))
            } or None
            continue
        vals = [s[k] for s in per_seed if s.get(k) is not None]
        mean[k] = statistics.fmean(vals) if vals else None
        sd[k] = statistics.stdev(vals) if len(vals) > 1 else (0.0 if vals else None)
    return mean, sd


def default_check(task: dict, submitted: Any) -> Any:
    from ukaidb.bench import checker  # owned by the datasets/tasks module

    return checker.check(task, submitted)


def build_report(
    run_dir: str | Path,
    tasks: list[dict] | None = None,
    check: CheckFn | None = None,
) -> dict[str, Any]:
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    tasks = tasks if tasks is not None else load_tasks()
    by_id = {t["id"]: t for t in tasks}
    check = check or default_check
    real = meta["agent"] in REAL_AGENTS
    model = meta.get("model") if real else None
    label = f"REAL ({model})" if real else "SIMULATED"
    conds: dict[str, Any] = {}
    for cond in meta["conditions"]:
        dirs = sorted((run_dir / cond).glob("seed*"), key=lambda p: int(p.name[4:]))
        sem = bool((meta.get("semantic") or {}).get(cond))
        per_seed = [seed_metrics(d, by_id, check, model, sem) for d in dirs]
        if not per_seed:
            continue
        mean, sd = _agg(per_seed)
        conds[cond] = {"seeds": len(per_seed), "mean": mean, "stdev": sd, "per_seed": per_seed}
    report = {
        "run_id": meta["run_id"],
        "agent": meta["agent"],
        "label": label,
        "model": model,
        "attempts": meta.get("attempts", 1),
        "spent_usd": meta.get("spent_usd"),
        "conditions": conds,
    }
    (run_dir / "report.json").write_text(json.dumps(report, indent=2))
    return report


_ROWS = [
    ("tasks_solved", "tasks solved"),
    ("tasks_attempted", "tasks attempted"),
    ("attempt_success_pct", "attempt success %"),
    ("scan_rows_total", "scan rows (total)"),
    ("scan_rows_per_task", "scan rows / task"),
    ("queries_per_task", "queries / task"),
    ("duplicate_query_pct", "duplicate query %"),
    ("shape_duplicate_pct", "shape-duplicate %"),
    ("cache_hit_rate", "cache hit rate"),
    ("derived_rate", "derived rate"),
    ("cross_task_reuse_pct", "cross-task reuse %"),
    ("metric_adoption_pct", "metric adoption %"),
    ("metric_query_pct", "metric queries %"),
    ("semantic_adoption_pct", "semantic adoption % (attempts using query_metrics)"),
    ("semantic_only_pct", "semantic-only % (query_metrics, no run_query)"),
    ("llm_input_tokens_per_solved", "LLM input tokens / solved"),
    ("llm_output_tokens_per_solved", "LLM output tokens / solved"),
    ("llm_turns_per_solved", "LLM turns / solved"),
    ("llm_cost_usd", "LLM cost USD"),
    ("warnings_per_query", "warnings / query (mean count)"),
    ("warned_query_pct", "queries with any warning %"),
    ("warned_then_cleaner_pct", "warned queries followed by a cleaner next query %"),
    ("trap_accuracy_pct", "trap accuracy % (attempts)"),
    ("control_accuracy_pct", "control accuracy % (attempts)"),
    ("guard_false_alarm_pct", "guard false-alarm % (correct attempts warned)"),
    ("guard_flagged_wrong_pct", "guard flagged % of wrong attempts"),
    ("guard_ms_median", "guard ms (median)"),
    ("wall_s", "wall time (s)"),
    ("est_error_median", "estimator error median"),
    ("est_error_p90", "estimator error p90"),
]


_PER_ATTEMPT = ("scan_rows_per_task", "queries_per_task")


def _fmt(v: float | None) -> str:
    if v is None:
        return "n/a"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    return f"{v:.3f}".rstrip("0").rstrip(".") if v != int(v) else f"{int(v)}"


def format_report(report: dict[str, Any]) -> str:
    conds = report["conditions"]
    names = list(conds)
    out = [
        f"# Bench report {report['run_id']}",
        "",
        f"Agent: {report['agent']} | {report['label']}"
        + (f" | {report['attempts']} attempts per task" if report.get("attempts", 1) > 1 else ""),
        "Values are mean (stdev) across seeds; "
        + ", ".join(f"{c}: {conds[c]['seeds']} seeds" for c in names)
        + ".",
        "",
        "| metric | " + " | ".join(names) + " |",
        "|---|" + "---|" * len(names),
    ]
    for key, label in _ROWS:
        none = not any(conds[c]["mean"].get(key) is not None for c in names)
        optional = key.startswith(("llm", "guard", "trap", "control", "semantic"))
        if none and (optional or key == "attempt_success_pct"):
            continue
        if report.get("attempts", 1) > 1 and key in _PER_ATTEMPT:
            label = label.replace("/ task", "/ attempt")
        cells = [
            f"{_fmt(conds[c]['mean'].get(key))} ({_fmt(conds[c]['stdev'].get(key))})" for c in names
        ]
        out.append(f"| {label} | " + " | ".join(cells) + " |")
    by_trap = {c: conds[c]["mean"].get("trap_accuracy_by_trap") or {} for c in names}
    traps = sorted({t for d in by_trap.values() for t in d})
    for t in traps:
        cells = []
        for c in names:
            m = (conds[c]["mean"].get("trap_accuracy_by_trap") or {}).get(t)
            v = (conds[c]["stdev"].get("trap_accuracy_by_trap") or {}).get(t)
            cells.append(f"{_fmt(m)} ({_fmt(v)})")
        out.append(f"| trap accuracy % {t} | " + " | ".join(cells) + " |")
    if report.get("spent_usd") is not None:
        out += ["", f"LLM spend: ${report['spent_usd']:.4f}"]
    return "\n".join(out)
