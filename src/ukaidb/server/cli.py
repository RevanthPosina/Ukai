"""Command line front end for AgentEngine. Stdlib argparse only."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ukaidb import _name
from ukaidb.engine.errors import UkaiError

DEFAULT_DB = "data/ukai.duckdb"


def _common() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--db", default=DEFAULT_DB, help="DuckDB file (default: %(default)s)")
    p.add_argument(
        "--state", default=_name.STATE_DIR_DEFAULT, help="state dir (default: %(default)s)"
    )
    return p


def _prov_common() -> argparse.ArgumentParser:
    """Options of the provenance commands. They read the two logs in the state dir only, so
    --db and --lake are accepted for symmetry and used just to locate the state dir."""
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--db", default=DEFAULT_DB, help="DuckDB file (default: %(default)s)")
    p.add_argument("--lake", default=None, metavar="ROOT", help="DuckLake root (state: ROOT/state)")
    p.add_argument("--state", default=None, help="state dir (default: <lake>/state or the usual)")
    p.add_argument("--json", action="store_true")
    return p


def build_parser() -> argparse.ArgumentParser:
    common = _common()
    ap = argparse.ArgumentParser(
        prog=_name.CLI, description=f"{_name.PRODUCT}: agent-aware query control layer"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", parents=[common], help="load synthetic tables")
    p.add_argument("--synthetic", type=int, required=True, metavar="N", help="rows in trips")
    p.add_argument("--seed", type=int, default=0)

    p = sub.add_parser("run", parents=[common], help="run a query")
    p.add_argument("sql")
    p.add_argument("--agent", default="cli", metavar="ID")
    p.add_argument("--max-scan-rows", type=int, default=None)
    p.add_argument("--max-wall-ms", type=int, default=None)
    p.add_argument("--max-rows", type=int, default=None)
    p.add_argument("--idempotency-key", default=None, metavar="K")
    p.add_argument("--task", default=None, metavar="T")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "explain", parents=[common], help="what run() would do with a query, without running it"
    )
    p.add_argument("sql")
    p.add_argument("--agent", default="cli", metavar="ID")
    p.add_argument("--json", action="store_true", help="accepted; the output is always JSON")

    p = sub.add_parser("log", parents=[common], help="show the query log")
    p.add_argument("--tail", type=int, default=20, metavar="N")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("pool", help="manage pools")
    psub = p.add_subparsers(dest="pool_cmd", required=True)
    q = psub.add_parser("create", parents=[common])
    q.add_argument("name")
    q = psub.add_parser("discard", parents=[common])
    q.add_argument("id")
    psub.add_parser("list", parents=[common])

    prov = _prov_common()
    p = sub.add_parser("stats", parents=[prov], help="per-shape summary of the query log")
    p.add_argument("--by", choices=["shape", "agent", "task"], default="shape")
    p.add_argument("--top", type=int, default=20, metavar="N", help="rows to show (default: 20)")
    p = sub.add_parser("lineage", parents=[prov], help="where a query's answer came from")
    p.add_argument("query_id")
    p = sub.add_parser("impact", parents=[prov], help="what a write event made stale")
    p.add_argument("event_id")
    p = sub.add_parser("why", parents=[prov], help="which events invalidated a query's answer")
    p.add_argument("query_id")
    p = sub.add_parser(
        "explain-answer",
        parents=[prov],
        help="plain-language explanation of a semantic answer, checked against the model",
    )
    p.add_argument("query_id")
    p.add_argument("--model", required=True, metavar="PATH", help="semantic model JSON")
    p = sub.add_parser("events", parents=[prov], help="show the write-event log")
    p.add_argument("--tail", type=int, default=20, metavar="N")
    p = sub.add_parser("graph", help="provenance graph tools")
    gsub = p.add_subparsers(dest="graph_cmd", required=True)
    q = gsub.add_parser("export", parents=[prov], help="write nodes.parquet and edges.parquet")
    q.add_argument("dir")

    p = sub.add_parser("mcp", help="serve the MCP tools over stdio on a DuckLake or a DuckDB file")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--lake", metavar="ROOT", help="DuckLake root folder")
    src.add_argument("--db", metavar="FILE", help="plain DuckDB file")
    p.add_argument("--agent", default="mcp", metavar="ID")
    p.add_argument(
        "--state", default=None, help="state dir (default: <lake>/state or <FILE>.state)"
    )
    p.add_argument("--semantic", default=None, metavar="PATH", help="semantic model JSON")
    p.add_argument("--catalog", default=None, metavar="PATH", help="governed catalog JSON")

    p = sub.add_parser("lake", help="manage a DuckLake")
    lsub = p.add_subparsers(dest="lake_cmd", required=True)
    q = lsub.add_parser("init", help="create a DuckLake from the taxi and hits tables")
    q.add_argument("--root", required=True, metavar="ROOT")
    q.add_argument("--from", dest="source", default="data/real.duckdb", metavar="DUCKDB")
    q.add_argument("--force", action="store_true", help="replace an existing root")

    p = sub.add_parser("demo", help="narrated terminal walkthrough (works on a copy of the lake)")
    p.add_argument("--lake", default="data/lake", metavar="ROOT")
    p.add_argument("--offline", action="store_true", help="SIMULATED agents in act 1; no API key")
    p.add_argument(
        "--max-usd", type=float, default=0.10, help="LLM spend cap (default: %(default)s)"
    )
    p.add_argument("--pace", type=float, default=1.0, help="pause multiplier; 0 = no pauses")

    p = sub.add_parser(
        "demo-commerce",
        help="semantic layer walkthrough on a commerce database (no LLM calls)",
    )
    p.add_argument(
        "--db", default=None, metavar="FILE", help="commerce DuckDB file (never written)"
    )
    p.add_argument("--pace", type=float, default=1.0, help="pause multiplier; 0 = no pauses")
    return ap


def _make_engine(args: argparse.Namespace):
    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.engine.api import AgentEngine

    db = Path(args.db)
    db.parent.mkdir(parents=True, exist_ok=True)
    return AgentEngine(DuckDBBackend(str(db)), state_dir=args.state)


def _dump(obj: Any) -> str:
    return json.dumps(obj, default=str)


def _cell(v: Any) -> str:
    return "NULL" if v is None else str(v)


def _text_table(columns: list[str], rows: list[dict]) -> str:
    body = [[_cell(r.get(c)) for c in columns] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in body]) for i, c in enumerate(columns)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True)).rstrip()]
    lines.append("  ".join("-" * w for w in widths))
    for r in body:
        lines.append("  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)).rstrip())
    return "\n".join(lines)


def _cmd_init(engine, args) -> int:
    from ukaidb.bench.synthetic import make_big, make_trips

    engine.load_table("trips", make_trips(args.synthetic, args.seed))
    engine.load_table("big", make_big(1_000_000))
    print(
        f"initialized {args.db}: trips={args.synthetic} rows (seed {args.seed}), "
        "big=1000000 rows (synthetic data)"
    )
    return 0


def _cmd_run(engine, args) -> int:
    from ukaidb.engine.session import Budget

    budget = Budget(
        max_scan_rows=args.max_scan_rows,
        max_wall_ms=args.max_wall_ms,
        max_rows_returned=args.max_rows,
    )
    session = engine.session(args.agent, budget=budget)
    try:
        res = engine.run(session, args.sql, idempotency_key=args.idempotency_key, task_id=args.task)
    finally:
        engine.close_session(session)
    columns = list(res.table.column_names)
    rows = res.table.to_pylist()
    if args.json:
        prov = res.provenance
        print(
            _dump(
                {
                    "outcome": res.outcome,
                    "rows": rows,
                    "columns": columns,
                    "provenance": {
                        "query_id": prov.query_id,
                        "fp_exact": prov.fp_exact,
                        "snapshot_ids": prov.snapshot_ids,
                        "pool_id": prov.pool_id,
                    },
                    "est_scan_rows": res.est_scan_rows,
                    "actual_scan_rows": res.actual_scan_rows,
                    "duration_ms": res.duration_ms,
                    "replay_of": res.replay_of,
                }
            )
        )
    else:
        print(_text_table(columns, rows))
        print(
            f"-- {res.outcome}; rows={len(rows)} est_scan_rows={res.est_scan_rows} "
            f"actual_scan_rows={res.actual_scan_rows} {res.duration_ms:.1f} ms"
        )
    return 0


def _cmd_explain(engine, args) -> int:
    session = engine.session(args.agent)
    try:
        out = engine.explain(session, args.sql)
    finally:
        engine.close_session(session)
    print(_dump(out))
    return 0


def _cmd_log(engine, args) -> int:
    rows = engine.read_log()
    n = max(args.tail, 0)
    rows = rows[-n:] if n else []
    for r in rows:
        if args.json:
            print(_dump(r))
        else:
            sql = " ".join(str(r.get("sql") or "").split())
            if len(sql) > 60:
                sql = sql[:57] + "..."
            print(
                f"{r.get('ts')} {r.get('outcome')} {r.get('agent_id')} {r.get('fp_exact')} "
                f"est={r.get('est_scan_rows')} actual={r.get('actual_scan_rows')} {sql}"
            )
    return 0


def _cmd_pool(engine, args) -> int:
    if args.pool_cmd == "create":
        print(engine.create_pool(args.name))
    elif args.pool_cmd == "discard":
        engine.discard_pool(args.id)
        print(f"discarded {args.id}")
    else:
        for pid in engine.backend.pools():
            print(pid)
    return 0


def _state_dir(args: argparse.Namespace) -> Path:
    if args.state:
        return Path(args.state)
    return Path(args.lake) / "state" if args.lake else Path(_name.STATE_DIR_DEFAULT)


def _cmd_explain_answer(args) -> int:
    """Explain a semantic answer from its query-log row. Exit 1 on an unknown id, a row that
    was not a semantic query, or an unreadable model."""
    from ukaidb.engine.provenance import Provenance
    from ukaidb.engine.semantic import SemanticModel, explain_answer

    def fail(code: str, msg: str, hint: str | None = None) -> int:
        if args.json:
            print(_dump({"error": {"code": code, "message": msg, "hint": hint}}))
        else:
            print(f"error: {msg}" + (f" (hint: {hint})" if hint else ""), file=sys.stderr)
        return 1

    try:
        model = SemanticModel.load(args.model)
    except (OSError, ValueError) as e:
        return fail("bad_model", f"cannot load model {args.model}: {e}")
    g = Provenance.from_state_dir(_state_dir(args))
    try:
        row = g.query_row(args.query_id)
    except KeyError:
        return fail("unknown_id", f"unknown query id {args.query_id}")
    try:
        text = explain_answer(model, row, provenance=g)
    except UkaiError as e:
        return fail(e.code, e.message, e.hint)
    print(_dump({"query_id": args.query_id, "explanation": text}) if args.json else text)
    return 0


def _cmd_prov(args) -> int:
    """lineage / impact / why / events / graph export, from the logs in the state dir."""
    from ukaidb.engine.events import read_jsonl
    from ukaidb.engine.provenance import Provenance

    state = _state_dir(args)
    if args.cmd == "events":
        rows = read_jsonl(state / "events.jsonl")
        n = max(args.tail, 0)
        for r in rows[-n:] if n else []:
            if args.json:
                print(_dump(r))
            else:
                where = f" pool={r['pool_id']}" if r.get("pool_id") else ""
                tbl = f" table={r['table']}" if r.get("table") else ""
                print(
                    f"{r.get('ts')} {r.get('event_id')} {r.get('kind')}{where}{tbl} "
                    f"agent={r.get('agent_id')} rows={r.get('rows')} "
                    f"{r.get('before_token')} -> {r.get('after_token')}"
                )
        return 0
    g = Provenance.from_state_dir(state)
    try:
        if args.cmd == "lineage":
            out = g.lineage(args.query_id)
            if args.json:
                print(_dump(out))
            else:
                print(f"source:    {out['source']}")
                print("chain:     " + " -> ".join(out["chain"]))
                for t, snap in sorted(out["snapshots"].items()):
                    print(f"snapshot:  {t} = {snap}")
                for ev in out["events"]:
                    rows = g.event_rows(ev)
                    first = rows[0] if rows else {}
                    print(
                        f"event:     {ev} {first.get('kind')} {first.get('table') or ''}".rstrip()
                    )
        elif args.cmd == "impact":
            out = g.impact(args.event_id)
            if args.json:
                print(_dump(out))
            else:
                print(f"event {args.event_id} superseded {len(out['superseded'])} snapshot(s)")
                print(f"stale:      {len(out['stale'])} queries")
                print(f"pinned:     {len(out['pinned'])} pool queries (stale by design)")
                print(f"unaffected: {out['unaffected']} answered queries")
                for agent, d in sorted(out["by_agent"].items()):
                    print(f"  agent {agent}: stale={len(d['stale'])} pinned={len(d['pinned'])}")
                for task, d in sorted(out["by_task"].items()):
                    print(f"  task {task}: stale={len(d['stale'])} pinned={len(d['pinned'])}")
                for q in out["stale"]:
                    print(f"  stale  {q}")
                for q in out["pinned"]:
                    print(f"  pinned {q}")
        elif args.cmd == "why":
            evs = g.why_invalidated(args.query_id)
            if args.json:
                print(_dump({"query_id": args.query_id, "events": evs}))
            elif not evs:
                print("current: every snapshot this answer read is still current")
            else:
                for ev in evs:
                    rows = g.event_rows(ev)
                    first = rows[0] if rows else {}
                    tbls = ",".join(sorted({r["table"] for r in rows if r.get("table")}))
                    print(f"invalidated by {ev} {first.get('kind')} {tbls}".rstrip())
        else:
            paths = g.export(args.dir)
            print(_dump(paths) if args.json else f"wrote {paths['nodes']} and {paths['edges']}")
    except KeyError as e:
        msg = e.args[0] if e.args else "unknown id"
        if args.json:
            print(_dump({"error": {"code": "unknown_id", "message": msg}}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 2
    return 0


LAKE_TABLES = ("taxi", "hits")


def _cmd_stats(args) -> int:
    """Per-shape / agent / task summary, from the query log in the state dir only."""
    from ukaidb.engine.events import read_jsonl
    from ukaidb.engine.stats import query_stats

    rows = query_stats(read_jsonl(_state_dir(args) / "query_log.jsonl"), args.by)
    rows = rows[: max(args.top, 0)]
    if args.json:
        print(_dump(rows))
        return 0
    cols = [
        "key",
        "calls",
        "executed",
        "cache_hit",
        "derived",
        "deduped",
        "replay",
        "rejected",
        "killed",
        "error",
        "agents",
        "rows_scanned",
        "rows_saved",
        "p50_ms",
        "p95_ms",
        "example_sql",
    ]
    shown = []
    for r in rows:
        r = dict(r)
        r["key"] = str(r["key"])[:12]
        for k in ("p50_ms", "p95_ms"):
            r[k] = None if r[k] is None else f"{r[k]:.1f}"
        sql = " ".join(str(r["example_sql"] or "").split())
        r["example_sql"] = sql if len(sql) <= 50 else sql[:47] + "..."
        shown.append(r)
    print(_text_table(cols, shown))
    return 0


def _cmd_mcp(args) -> int:
    from ukaidb.engine.api import AgentEngine
    from ukaidb.engine.guards import Catalog
    from ukaidb.engine.semantic import SemanticModel
    from ukaidb.server.mcp import serve_stdio

    try:
        semantic = SemanticModel.load(args.semantic) if args.semantic else None
        catalog = Catalog.load(args.catalog) if args.catalog else None
    except (OSError, ValueError, KeyError) as e:
        print(f"error: cannot load model or catalog: {e}", file=sys.stderr)
        return 1
    if args.lake:
        from ukaidb.backend.ducklake import DuckLakeBackend

        root = Path(args.lake)
        if not (root / "meta.ducklake").exists():
            print(f"error: no lake at {root}; run `{_name.CLI} lake init`", file=sys.stderr)
            return 1
        backend: Any = DuckLakeBackend(root)
        state = args.state or root / "state"
    else:
        from ukaidb.backend.duckdb import DuckDBBackend

        db = Path(args.db)
        if not db.is_file():
            print(f"error: no database at {db}", file=sys.stderr)
            return 1
        backend = DuckDBBackend(str(db))
        state = args.state or db.with_name(db.name + ".state")
    engine = AgentEngine(backend, state_dir=state)
    try:
        serve_stdio(engine, args.agent, semantic=semantic, catalog=catalog)
    finally:
        engine.close()
    return 0


def _cmd_lake(args) -> int:
    import shutil

    from ukaidb.backend.duckdb import DuckDBBackend
    from ukaidb.backend.ducklake import DuckLakeBackend
    from ukaidb.engine.api import AgentEngine

    root, src = Path(args.root), Path(args.source)
    if not src.exists():
        print(f"error: source {src} not found", file=sys.stderr)
        return 1
    if root.exists():
        if not args.force:
            print(f"error: {root} exists; pass --force to replace it", file=sys.stderr)
            return 1
        shutil.rmtree(root)
    source = DuckDBBackend(str(src))
    engine = AgentEngine(DuckLakeBackend(root), state_dir=root / "state")
    try:
        source.open_session("src")
        for name in LAKE_TABLES:
            engine.load_table(name, source.execute("src", f"SELECT * FROM {name}").table)
            print(f"loaded {name}")
    finally:
        source.close()
        engine.close()
    print(f"lake ready at {root}")
    return 0


def _cmd_demo(args) -> int:
    from ukaidb.server.demo import Out, run_demo

    return run_demo(
        args.lake,
        offline=args.offline,
        max_usd=args.max_usd,
        pace=args.pace,
        out=Out(pace=args.pace),
    )


def _cmd_demo_commerce(args) -> int:
    from ukaidb.server.demo import Out
    from ukaidb.server.demo_commerce import run_demo

    return run_demo(args.db, pace=args.pace, out=Out(pace=args.pace))


_HANDLERS = {
    "init": _cmd_init,
    "run": _cmd_run,
    "explain": _cmd_explain,
    "log": _cmd_log,
    "pool": _cmd_pool,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_json = bool(getattr(args, "json", False)) or args.cmd == "explain"
    engine = None
    try:
        if args.cmd in ("lineage", "impact", "why", "events", "graph"):
            return _cmd_prov(args)
        if args.cmd == "explain-answer":
            return _cmd_explain_answer(args)
        if args.cmd == "stats":
            return _cmd_stats(args)
        if args.cmd in ("mcp", "lake", "demo", "demo-commerce"):
            handlers = {
                "mcp": _cmd_mcp,
                "lake": _cmd_lake,
                "demo": _cmd_demo,
                "demo-commerce": _cmd_demo_commerce,
            }
            return handlers[args.cmd](args)
        engine = _make_engine(args)
        return _HANDLERS[args.cmd](engine, args)
    except UkaiError as e:
        if as_json:
            print(_dump({"error": e.to_dict()}))
        else:
            hint = f" (hint: {e.hint})" if e.hint else ""
            print(f"error {e.code}: {e.message}{hint}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    finally:
        if engine is not None:
            engine.close()


if __name__ == "__main__":
    sys.exit(main())
