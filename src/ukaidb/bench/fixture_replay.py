"""Phase 12B: replay an agent's final SQL against generated trap fixtures.

An agent can pass a task on the real warehouse by luck (the trap does not bite on
that data). Re-running its SQL on several freshly generated fixtures, and grading
each result against the reference SQL on the same fixture, separates correct
SQL from lucky SQL. Contracts: docs/DECISIONS.md "Phase 12 contracts" (12B).
Engine/Backend protocol only; never duckdb directly.
"""

from __future__ import annotations

import argparse
import atexit
import itertools
import json
import tempfile
from pathlib import Path
from typing import Any

import pyarrow as pa

from ukaidb.bench import checker, commerce
from ukaidb.bench.datasets import json_safe
from ukaidb.engine.api import AgentEngine

FIXTURE_SEEDS = (1, 2, 3, 4, 5)
FIXTURE_ORDERS = 2000
GRADES = ("correct", "lucky", "wrong", "unreplayable")
_UNTRUSTED_PREFIX = "UNTRUSTED DATA"


class ReplayResult(checker.CheckResult):
    """A checker.CheckResult that also exposes `.passed` (alias of `.correct`)."""

    @property
    def passed(self) -> bool:
        return self.correct


_ENGINES: list[AgentEngine] | None = None
_TRUTH: dict[tuple[str, int], Any] = {}


def fixture_tables(seed: int) -> dict[str, pa.Table]:
    return commerce.generate(seed=seed, n_orders=FIXTURE_ORDERS)


def _close_engines() -> None:
    global _ENGINES
    engines, _ENGINES = _ENGINES, None
    for e in engines or []:
        try:
            e.close()
        except Exception:
            pass


def fixture_engines() -> list[AgentEngine]:
    """One isolated engine per fixture seed, loaded once per process."""
    global _ENGINES
    if _ENGINES is None:
        engines = []
        for seed in FIXTURE_SEEDS:
            e = AgentEngine(state_dir=tempfile.mkdtemp(prefix="ukai-fixture-"))
            commerce.load(e, fixture_tables(seed))
            engines.append(e)
        _ENGINES = engines
        atexit.register(_close_engines)
    return _ENGINES


def _shape(task: dict, rows: list[list]) -> Any:
    if task["answer"]["kind"] == "scalar":
        if len(rows) != 1 or len(rows[0]) != 1:
            return rows  # not a scalar: the checker will reject it
        return rows[0][0]
    return rows


def _project(rows: list[list], cols: tuple[int, ...] | None) -> list[list]:
    if cols is None:
        return rows
    return [[r[i] for i in cols] for r in rows]


def _answer(engine: AgentEngine, task: dict, sql: str, cols: tuple[int, ...] | None = None) -> Any:
    s = engine.session("fixture-replay")
    try:
        t = engine.run(s, sql).table
    finally:
        engine.close_session(s)
    columns = [c.to_pylist() for c in t.columns]
    rows = [[json_safe(c[i]) for c in columns] for i in range(t.num_rows)]
    return _shape(task, _project(rows, cols))


def _truth(task: dict, idx: int, engine: AgentEngine) -> Any:
    key = (task["id"], idx)
    if key not in _TRUTH:
        _TRUTH[key] = _answer(engine, task, task["reference_sql"])
    return _TRUTH[key]


def replay(
    task: dict, sql: str, cols: tuple[int, ...] | None = None
) -> list[checker.CheckResult | None]:
    """Per fixture: the check of `sql`'s result (projected to `cols`, if given) against the
    reference result, or None on error."""
    out: list[checker.CheckResult | None] = []
    for idx, engine in enumerate(fixture_engines()):
        truth = _truth(task, idx, engine)
        try:
            ans = _answer(engine, task, sql, cols)
        except Exception:
            out.append(None)
            continue
        if truth is None and task["answer"]["kind"] == "scalar":
            # the reference is NULL on this fixture (e.g. no sales that day); the checker
            # would fall back to the stored truth, so compare the NULLs here
            res = checker.CheckResult(ans is None, "ok" if ans is None else "expected NULL")
        else:
            res = checker.check(task, ans, truth=truth)
        out.append(ReplayResult(res.correct, res.reason))
    return out


def grade(
    task: dict, sql: str | None, real_passed: bool, cols: tuple[int, ...] | None = None
) -> str:
    if not real_passed:
        return "wrong"
    if not sql:
        return "unreplayable"
    results = replay(task, sql, cols)
    if any(r is None for r in results):
        return "unreplayable"
    if any(not r.correct for r in results if r is not None):
        return "lucky"
    return "correct"


def _body(content: Any) -> dict | None:
    """Parse a tool result: 'UNTRUSTED DATA (...):\\n' + JSON."""
    if not isinstance(content, str):
        return None
    if content.startswith(_UNTRUSTED_PREFIX):
        _, _, content = content.partition("\n")
    try:
        v = json.loads(content)
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def final_sql(row: dict) -> str | None:
    """SQL of the last successful data call before the last submit_answer."""
    msgs = row.get("messages") or []
    results: dict[str, dict | None] = {}
    calls: list[tuple[str, dict]] = []  # (name, call) in order, with args parsed
    for m in msgs:
        if m.get("role") == "tool" and m.get("tool_call_id"):
            results[m["tool_call_id"]] = _body(m.get("content"))
        elif m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                calls.append((fn.get("name", ""), {"id": tc.get("id"), "args": args}))
    last_submit = max((i for i, (n, _) in enumerate(calls) if n == "submit_answer"), default=None)
    upto = calls if last_submit is None else calls[:last_submit]
    for name, c in reversed(upto):
        body = results.get(c["id"])
        if not body or body.get("status") != "ok":
            continue
        if name == "run_query":
            sql = c["args"].get("sql") if isinstance(c["args"], dict) else None
        elif name == "query_metrics":
            sql = body.get("sql")
        else:
            continue
        if isinstance(sql, str) and sql.strip():
            return sql
    return None


def _parse_calls(row: dict) -> tuple[list[tuple[str, dict]], dict[str, dict | None]]:
    """(name, {"id", "args"}) for each tool call in order, and tool results by call id."""
    results: dict[str, dict | None] = {}
    calls: list[tuple[str, dict]] = []
    for m in row.get("messages") or []:
        if m.get("role") == "tool" and m.get("tool_call_id"):
            results[m["tool_call_id"]] = _body(m.get("content"))
        elif m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                calls.append((fn.get("name", ""), {"id": tc.get("id"), "args": args}))
    return calls, results


def answer_source(task: dict, row: dict) -> tuple[str, tuple[int, ...]] | None:
    """The (sql, column indices) whose result produced the submitted answer, or None."""
    calls, results = _parse_calls(row)
    last_submit = max((i for i, (n, _) in enumerate(calls) if n == "submit_answer"), default=None)
    if last_submit is None:
        return None
    args = calls[last_submit][1]["args"]
    if not isinstance(args, dict) or args.get("answer") is None:
        return None
    submitted = args["answer"]
    scalar = task["answer"]["kind"] == "scalar"
    if scalar:
        width = 1
    elif isinstance(submitted, list) and submitted and isinstance(submitted[0], list | tuple):
        width = len(submitted[0])
    else:
        return None
    for name, c in reversed(calls[:last_submit]):
        body = results.get(c["id"])
        if not body or body.get("status") != "ok" or body.get("truncated"):
            continue
        if name == "run_query":
            sql = c["args"].get("sql") if isinstance(c["args"], dict) else None
        elif name == "query_metrics":
            sql = body.get("sql")
        else:
            continue
        rows = body.get("rows")
        if not (isinstance(sql, str) and sql.strip() and isinstance(rows, list)):
            continue
        ncols = len(body.get("columns") or (rows[0] if rows and isinstance(rows[0], list) else []))
        if (
            width < 1
            or width > ncols
            or any(not isinstance(r, list) or len(r) != ncols for r in rows)
        ):
            continue
        for sel in itertools.permutations(range(ncols), width):
            projected = _project(rows, sel)
            if scalar:
                if len(projected) != 1:
                    continue
                projected = projected[0][0]
            if checker.check(task, projected, truth=submitted).correct:
                return sql, tuple(sel)
    return None


def regrade_run(run_dir: str | Path, tasks_path: str | Path = commerce.TASKS_PATH) -> dict:
    run_dir = Path(run_dir)
    tasks = {t["id"]: t for t in json.loads(Path(tasks_path).read_text())}
    out: dict[str, Any] = {}
    rows: list[dict] = []
    for tpath in sorted(run_dir.glob("*/seed*/transcripts.jsonl")):
        cond = tpath.parent.parent.name
        counts = out.setdefault(cond, dict.fromkeys(GRADES, 0))
        for line in tpath.read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("passed") is None:
                continue
            task = tasks.get(r.get("task_id"))
            if task is None:
                continue
            src = answer_source(task, r)
            sql, cols = src if src else (None, None)
            g = grade(task, sql, bool(r["passed"]), cols)
            counts[g] += 1
            rows.append({"id": r.get("id"), "condition": cond, "task_id": r["task_id"], "grade": g})
    out["rows"] = rows
    (run_dir / "regrade.json").write_text(json.dumps(out, indent=2) + "\n")
    return out


def _table(result: dict) -> str:
    head = f"{'condition':<14}" + "".join(f"{g:>14}" for g in GRADES)
    lines = [head]
    for cond, c in result.items():
        if cond == "rows":
            continue
        lines.append(f"{cond:<14}" + "".join(f"{c[g]:>14}" for g in GRADES))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m ukaidb.bench.fixture_replay")
    p.add_argument("run_dir")
    p.add_argument("--tasks", default=str(commerce.TASKS_PATH))
    a = p.parse_args(argv)
    result = regrade_run(a.run_dir, a.tasks)
    print(_table(result))
    print(f"wrote {Path(a.run_dir) / 'regrade.json'}")


if __name__ == "__main__":
    main()
