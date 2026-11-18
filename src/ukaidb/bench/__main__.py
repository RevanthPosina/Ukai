"""`python -m ukaidb.bench`: run | estimate | report."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from ukaidb.agents.claude_agent import PRICES, ClaudeAgent, SpendMeter, default_model
from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.bench import harness

DEFAULT_DB = "data/real.duckdb"
DEFAULT_OUT = "data/runs"


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m ukaidb.bench")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run a benchmark")
    p.add_argument("--agent", choices=["scripted", "claude"], required=True)
    p.add_argument("--condition", default="A", help="A, B or A,B (A = no cache, B = cache)")
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--split", choices=["dev", "heldout", "all"], default="dev")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--out", default=DEFAULT_OUT)
    p.add_argument("--max-usd", type=float, default=5.0)
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument("--model", default=None, help="claude model id (default: $UKAI_AGENT_MODEL)")
    p.add_argument("--max-wall-ms", type=int, default=120_000, help="per-query wall limit")
    p.add_argument("--tasks", default=None, help="tasks.json override")

    p = sub.add_parser("estimate", help="print a cost estimate; makes no API calls")
    p.add_argument("--agent", choices=["claude"], default="claude")
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--conditions", default="A,B")
    p.add_argument("--split", choices=["dev", "heldout", "all"], default="all")
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--tasks", default=None)

    p = sub.add_parser("report", help="metrics for a finished run")
    p.add_argument("--run", required=True)
    p.add_argument("--tasks", default=None)
    return ap


def _conditions(s: str) -> list[str]:
    conds = [c.strip().upper() for c in s.split(",") if c.strip()]
    if not conds or any(c not in ("A", "B") for c in conds):
        raise SystemExit(f"conditions must be A, B or A,B (got {s!r})")
    return conds


def _engine_factory(db: str):
    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.engine.api import AgentEngine

    def make(state_dir: Path, cache_enabled: bool):
        return AgentEngine(DuckDBBackend(db), state_dir=state_dir, cache_enabled=cache_enabled)

    return make


def cmd_estimate(a: argparse.Namespace) -> int:
    tasks = harness.select_tasks(harness.load_tasks(a.tasks), a.split, a.max_tasks)
    if a.model and a.model not in PRICES:
        print(f"unknown model {a.model!r}; known: {sorted(PRICES)}", file=sys.stderr)
        return 2
    print(harness.estimate_text(len(tasks), a.seeds, _conditions(a.conditions), a.model))
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    conds = _conditions(a.condition)
    tasks = harness.select_tasks(harness.load_tasks(a.tasks), a.split, a.max_tasks)
    meter: SpendMeter | None = None
    model: str | None = None
    row_cap = 50
    if a.agent == "claude":
        model = a.model or default_model()
        if model not in PRICES:
            print(f"unknown model {model!r}; known: {sorted(PRICES)}. Refusing.", file=sys.stderr)
            return 2
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print(
                "ANTHROPIC_API_KEY is not set; the claude agent makes paid API calls "
                "and will not start without it.",
                file=sys.stderr,
            )
            return 3
        print(harness.estimate_text(len(tasks), a.seeds, conds, model))
        est = harness.estimate_cost(model, len(tasks), a.seeds, len(conds))["usd"]
        if est > a.max_usd:
            print(
                f"WARNING: estimate ${est:.2f} exceeds --max-usd ${a.max_usd:.2f}; "
                "the run will stop at the cap."
            )
        meter = SpendMeter(model, a.max_usd)
        import anthropic

        client = anthropic.Anthropic()

        def agent_factory(seed: int):
            return lambda: ClaudeAgent(client, model=model, meter=meter)
    else:
        row_cap = 10_000  # simulated agent submits the exact reference result

        def agent_factory(seed: int):
            return lambda: ScriptedAgent(seed)

    run_dir = harness.run_benchmark(
        tasks,
        agent_kind=a.agent,
        model=model,
        conditions=conds,
        seeds=a.seeds,
        workers=a.workers,
        out_dir=a.out,
        engine_factory=_engine_factory(a.db),
        agent_factory=agent_factory,
        meter=meter,
        row_cap=row_cap,
        max_wall_ms=a.max_wall_ms,
        extra_meta={"split": a.split, "db": a.db, "max_usd": a.max_usd if meter else None},
    )
    print(f"run dir: {run_dir}")
    print(harness.format_report(harness.build_report(run_dir, tasks)))
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    tasks = harness.load_tasks(a.tasks)
    report = harness.build_report(a.run, tasks)
    print(harness.format_report(report))
    print(f"\nwrote {Path(a.run) / 'report.json'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    return {"run": cmd_run, "estimate": cmd_estimate, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
