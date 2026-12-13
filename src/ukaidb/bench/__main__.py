"""`python -m ukaidb.bench`: run, estimate, subplans, replay, engine-replay, report, reproduce."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ukaidb.agents import ollama_agent
from ukaidb.agents.claude_agent import PRICES, ClaudeAgent, SpendMeter, default_model
from ukaidb.agents.ollama_agent import OllamaAgent
from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.bench import harness
from ukaidb.engine.guards import Catalog
from ukaidb.engine.semantic import SemanticModel

DEFAULT_DB = "data/real.duckdb"
DEFAULT_OUT = "data/runs"


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m ukaidb.bench")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run a benchmark")
    p.add_argument("--agent", choices=["scripted", "claude", "ollama"], required=True)
    p.add_argument(
        "--condition",
        default="A",
        help="A, B, S or a comma list (A = no cache, B = cache, S = cache + scorecard)",
    )
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--split", choices=["dev", "heldout", "open", "all"], default="dev")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--out", default=DEFAULT_OUT)
    p.add_argument("--max-usd", type=float, default=5.0)
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument(
        "--model",
        default=None,
        help="model id (claude: $UKAI_AGENT_MODEL; ollama: $UKAI_OLLAMA_MODEL)",
    )
    p.add_argument("--max-wall-ms", type=int, default=120_000, help="per-query wall limit")
    p.add_argument("--tasks", default=None, help="tasks.json override")
    p.add_argument("--attempts", type=int, default=1, help="parallel attempts per task")
    p.add_argument(
        "--save-transcripts",
        action="store_true",
        help="write per-seed transcripts.jsonl (autopsy generic JSONL: messages + passed)",
    )
    p.add_argument(
        "--catalog",
        default=None,
        help="governed catalog JSON (e.g. src/ukaidb/bench/commerce_catalog.json); shown in "
        "get_schema for every condition and enforced as guards in condition G",
    )
    p.add_argument(
        "--semantic",
        default=None,
        metavar="PATH",
        help="semantic model JSON (e.g. src/ukaidb/bench/commerce_semantic.json); required by "
        "condition L, which offers the query_metrics and explain_answer tools",
    )

    p = sub.add_parser("estimate", help="print a cost estimate; makes no API calls")
    p.add_argument("--agent", choices=["claude", "ollama"], default="claude")
    p.add_argument("--seeds", type=int, default=3)
    p.add_argument("--conditions", default="A,B")
    p.add_argument("--split", choices=["dev", "heldout", "open", "all"], default="all")
    p.add_argument("--max-tasks", type=int, default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--tasks", default=None)
    p.add_argument("--attempts", type=int, default=1, help="parallel attempts per task")

    p = sub.add_parser("subplans", help="physical sub-plan redundancy for a finished run")
    p.add_argument("--run", required=True)
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("replay", help="offline derivation-cache replay of a finished run")
    p.add_argument("--run", required=True)
    p.add_argument("--condition", default="A", help="A, B or A,B")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "engine-replay", help="replay a finished run's SQL through a fresh engine (offline)"
    )
    p.add_argument("--run", required=True)
    p.add_argument("--condition", default="A", help="condition whose logs are replayed")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--derive", choices=["on", "off", "both"], default="both")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "reproduce",
        help="verify data, run the free studies, write a fresh report (never results.md)",
    )
    p.add_argument("--paid", action="store_true", help="also run the headline A,B,D benchmark")
    p.add_argument("--max-usd", type=float, default=2.5)
    p.add_argument("--out", default="docs/reproduced.md")
    p.add_argument("--dry", action="store_true", help="print commands only; run nothing")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--raw-dir", default="data/raw")
    p.add_argument("--runs-dir", default=DEFAULT_OUT)

    p = sub.add_parser(
        "stash-replay", help="offline: per-shape stashed estimates vs the planner (Phase 8D)"
    )
    p.add_argument("--runs", nargs="+", required=True, help="run dirs")
    p.add_argument("--condition", default="A,B,D")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("report", help="metrics for a finished run")
    p.add_argument("--run", required=True)
    p.add_argument("--tasks", default=None)
    return ap


def _anthropic_credentials() -> bool:
    """True if the SDK can find credentials: env key/token, a named profile, or an
    `ant auth login` profile on disk. Never reads the credential itself."""
    env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE")
    if any(os.environ.get(k) for k in env):
        return True
    cfg = os.environ.get("ANTHROPIC_CONFIG_DIR") or str(Path.home() / ".config" / "anthropic")
    return any((Path(cfg) / "credentials").glob("*.json"))


def _conditions(s: str) -> list[str]:
    conds = [c.strip().upper() for c in s.split(",") if c.strip()]
    if not conds or any(c not in harness.CONDITIONS for c in conds):
        raise SystemExit(
            f"conditions must be a comma list of {', '.join(sorted(harness.CONDITIONS))} "
            f"(got {s!r})"
        )
    return conds


def _engine_factory(db: str):
    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.engine.api import AgentEngine

    def make(state_dir: Path, cache_enabled: bool):
        return AgentEngine(DuckDBBackend(db), state_dir=state_dir, cache_enabled=cache_enabled)

    return make


def _ollama_check(model: str, host: str) -> str | None:
    """Error message if the server is unreachable or the model is not installed."""
    try:
        installed = ollama_agent.list_models(host)
    except (OSError, ValueError) as e:
        return (
            f"Ollama is not reachable at {host} ({type(e).__name__}: {e}). "
            "Is `ollama serve` running?"
        )
    if not ollama_agent.model_installed(model, installed):
        return f"Ollama model {model!r} is not installed at {host}; installed: {sorted(installed)}"
    return None


def _ollama_tokens_per_s(model: str, host: str) -> float | None:
    """One tiny live call; generation tokens per second, or None if it can't be measured."""
    try:
        r = ollama_agent.http_post(
            f"{host}/api/generate",
            {
                "model": model,
                "stream": False,
                "prompt": "Count from 1 to 40, separated by spaces.",
                "options": {"temperature": 0, "num_predict": 64},
            },
            120,
        )
        n, ns = int(r["eval_count"]), int(r["eval_duration"])
        return n / (ns / 1e9) if n and ns else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _estimate_ollama(a: argparse.Namespace, tasks: list[dict]) -> int:
    model = a.model or ollama_agent.default_model()
    host = ollama_agent.normalize_host(ollama_agent.default_host())
    conds = _conditions(a.conditions)
    runs = len(tasks) * a.seeds * len(conds) * a.attempts
    print(f"ollama:{model} is free (local): cost $0. Runs = {runs}.")
    err = _ollama_check(model, host)
    tps = None if err else _ollama_tokens_per_s(model, host)
    if tps is None:
        print(f"Wall time: unknown ({err or 'could not measure tokens/s'}).")
        return 0
    out_tok = harness.EST_OUT_PER_TURN * harness.EST_TURNS * runs
    secs = out_tok / tps
    print(
        f"Measured generation speed: {tps:.1f} tokens/s (one tiny live call). Using the "
        f"harness output-token assumption ({out_tok:,} tokens), generation alone is about "
        f"{secs / 60:.0f} min; prompt processing and queries are extra, so treat as a lower bound."
    )
    return 0


def cmd_estimate(a: argparse.Namespace) -> int:
    if a.attempts < 1:
        raise SystemExit("--attempts must be >= 1")
    tasks = harness.select_tasks(harness.load_tasks(a.tasks), a.split, a.max_tasks)
    if a.agent == "ollama":
        return _estimate_ollama(a, tasks)
    if a.model and a.model not in PRICES:
        print(f"unknown model {a.model!r}; known: {sorted(PRICES)}", file=sys.stderr)
        return 2
    print(
        harness.estimate_text(
            len(tasks), a.seeds, _conditions(a.conditions), a.model, attempts=a.attempts
        )
    )
    return 0


def cmd_run(a: argparse.Namespace) -> int:
    if a.attempts < 1:
        raise SystemExit("--attempts must be >= 1")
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
        if not _anthropic_credentials():
            print(
                "No Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`. "
                "The claude agent makes paid API calls and will not start without them.",
                file=sys.stderr,
            )
            return 3
        print(harness.estimate_text(len(tasks), a.seeds, conds, model, attempts=a.attempts))
        est = harness.estimate_cost(model, len(tasks), a.seeds, len(conds), a.attempts)["usd"]
        if est > a.max_usd:
            print(
                f"WARNING: estimate ${est:.2f} exceeds --max-usd ${a.max_usd:.2f}; "
                "the run will stop at the cap."
            )
        meter = SpendMeter(model, a.max_usd)
        import anthropic

        client = anthropic.Anthropic(max_retries=10)  # parallel attempts hit rate limits

        def agent_factory(seed: int):
            return lambda: ClaudeAgent(client, model=model, meter=meter)
    elif a.agent == "ollama":
        name = a.model or ollama_agent.default_model()
        host = ollama_agent.normalize_host(ollama_agent.default_host())
        err = _ollama_check(name, host)
        if err:
            print(err, file=sys.stderr)
            return 3
        model = f"ollama:{name}"
        print("cost: $0 (local)")
        if a.workers > 1:
            print(
                f"WARNING: --workers {a.workers} with Ollama: it serializes requests, so "
                "wall times will reflect queueing."
            )

        def agent_factory(seed: int):
            return lambda: OllamaAgent(model=name, host=host)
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
        attempts=a.attempts,
        save_transcripts=a.save_transcripts,
        catalog=Catalog.load(a.catalog) if a.catalog else None,
        semantic=SemanticModel.load(a.semantic) if a.semantic else None,
        extra_meta={
            "split": a.split,
            "db": a.db,
            "max_usd": a.max_usd if meter else None,
            "catalog_path": a.catalog,
            "semantic_path": a.semantic,
        },
    )
    print(f"run dir: {run_dir}")
    text = harness.format_report(harness.build_report(run_dir, tasks))
    (Path(run_dir) / "report.md").write_text(text + "\n")
    print(text)
    return 0


def cmd_report(a: argparse.Namespace) -> int:
    tasks = harness.load_tasks(a.tasks)
    report = harness.build_report(a.run, tasks)
    text = harness.format_report(report)
    (Path(a.run) / "report.md").write_text(text + "\n")
    print(text)
    print(f"\nwrote {Path(a.run) / 'report.json'} and {Path(a.run) / 'report.md'}")
    return 0


def cmd_subplans(a: argparse.Namespace) -> int:
    from ukaidb.bench.legacy import subplans

    result = subplans.analyze_run(a.run, a.db)
    print(json.dumps(result, indent=2) if a.json else subplans.format_table(result))
    return 0


def cmd_replay(a: argparse.Namespace) -> int:
    from ukaidb.bench.legacy import replay

    result = replay.replay_run(a.run, _conditions(a.condition))
    print(json.dumps(result, indent=2, default=str) if a.json else replay.format_markdown(result))
    return 0


def cmd_engine_replay(a: argparse.Namespace) -> int:
    from ukaidb.bench.legacy import engine_replay

    modes = ["off", "on"] if a.derive == "both" else [a.derive]
    result = engine_replay.engine_replay(a.run, a.condition.upper(), a.db, modes)
    print(
        json.dumps(result, indent=2, default=str)
        if a.json
        else engine_replay.format_markdown(result)
    )
    return 0


def cmd_reproduce(a: argparse.Namespace) -> int:
    from ukaidb.bench import reproduce

    return reproduce.reproduce(
        out=Path(a.out),
        paid=a.paid,
        max_usd=a.max_usd,
        dry=a.dry,
        db=a.db,
        raw_dir=a.raw_dir,
        runs_dir=a.runs_dir,
    )


def cmd_stash_replay(a) -> int:
    from ukaidb.bench.legacy import stash_replay as SR

    rep = SR.run([Path(r) for r in a.runs], tuple(a.condition.split(",")))
    print(json.dumps(rep, indent=2) if a.json else SR.format_report(rep))
    return 0


def main(argv: list[str] | None = None) -> int:
    a = _parser().parse_args(argv)
    return {
        "run": cmd_run,
        "estimate": cmd_estimate,
        "report": cmd_report,
        "subplans": cmd_subplans,
        "replay": cmd_replay,
        "engine-replay": cmd_engine_replay,
        "reproduce": cmd_reproduce,
        "stash-replay": cmd_stash_replay,
    }[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
