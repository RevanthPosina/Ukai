"""AgentEngine: the one public API. CLI, MCP, bench and agents call only this.

run() pipeline (order is part of the contract):
  1. safety check (engine/safety.py)          -> forbidden_statement
  2. fingerprint (engine/fingerprint.py)      -> sql_error if unparsable
  3. snapshot ids of referenced tables, resolved in the session's pool
  4. idempotency: key seen with a successful result -> return it (replay_of set),
     even if snapshots changed since; same key with different sql/params -> conflict
  5. cache lookup (key = fp_exact, snapshot ids, pool_id)  -> cache_hit, zero cost
  5b. derivation (cache_enabled and derive_enabled): no exact hit, but a cached result with the
     same core (FROM/WHERE/GROUP BY/HAVING/DISTINCT), snapshots and pool from which this query's
     columns and ORDER BY/LIMIT can be re-projected (engine/derive.py, run through
     Backend.derive) -> derived, zero cost, cached under this query's own key. Any derive
     failure falls through to step 6.
  6. single-flight join: identical key in flight -> wait, outcome deduped, zero cost.
     If the leader ended rejected/killed, the follower retries steps 5-9 once itself.
  7. explain -> est_scan_rows; admission vs Budget.max_scan_rows and AgentQuota
  8. execute with wall-time watchdog (interrupt at max_wall_ms)
  9. rows_returned check, debit quota by actual (or est), store result + cache entry
 10. append exactly one log row for this call, whatever the outcome
Errors raise UkaiError (with query_id set) after being logged.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow as pa

from ukaidb.backend.base import (
    Backend,
    BackendSQLError,
    ExecResult,
    Interrupted,
    MergeConflict,
    Plan,
)
from ukaidb.engine import derive as dv
from ukaidb.engine import guards as guards_mod
from ukaidb.engine.budget import BudgetManager
from ukaidb.engine.cache import CacheKey, ResultCache, SingleFlight, make_key
from ukaidb.engine.errors import UkaiError
from ukaidb.engine.estimator import estimate as plan_estimate
from ukaidb.engine.events import EventLog
from ukaidb.engine.fingerprint import fingerprint, query_features
from ukaidb.engine.log import QueryLog
from ukaidb.engine.poolsql import parse_assignments, validate_where
from ukaidb.engine.provenance import Provenance as ProvenanceGraph
from ukaidb.engine.safety import check_safe
from ukaidb.engine.scorecard import TableRowCounts, build_scorecard, lint
from ukaidb.engine.session import AgentQuota, Budget, Role, Session
from ukaidb.engine.sqlerrors import classify as classify_sql_error
from ukaidb.engine.stats import query_stats as compute_query_stats
from ukaidb.engine.types import Fingerprint, Provenance, QueryResult

_OUTCOME_BY_CODE = {
    "forbidden_statement": "rejected",
    "budget_scan_rows": "rejected",
    "budget_agent_rate": "rejected",
    "result_too_large": "rejected",
    "idempotency_conflict": "rejected",
    "unknown_pool": "rejected",
    "killed": "killed",
    "killed_wall_time": "killed",
    "sql_error": "error",
}
_SUCCESS = ("executed", "cache_hit", "deduped", "derived")


def _params_json(params: list | None) -> str | None:
    return json.dumps(params, default=str) if params else None


@dataclass
class _Call:
    session: Session
    sql: str
    params: list | None
    idem_key: str | None
    query_id: str
    t0: float
    row: dict[str, Any]
    plan: Plan | None = None  # set when this call explained its query


@dataclass
class _Served:
    """What a single-flight leader shares with its followers."""

    table: pa.Table
    query_id: str
    result_ref: str | None


@dataclass
class _Executed:
    table: pa.Table
    ex: ExecResult
    plan: Plan
    result_ref: str | None
    stable: bool  # snapshots unchanged across the execute


@dataclass
class _Watch:
    lock: threading.Lock = field(default_factory=threading.Lock)
    done: bool = False
    fired: bool = False


class AgentEngine:
    def __init__(
        self,
        backend: Backend | None = None,  # default: in-memory DuckDBBackend
        state_dir: str | Path | None = None,  # default: a fresh temp dir
        *,
        cache_max_bytes: int = 256 * 1024 * 1024,
        cache_ttl_s: float = 3600.0,
        cache_enabled: bool = True,
        derive_enabled: bool = True,  # derivation cache (step 5b); needs cache_enabled
        default_quota: AgentQuota = AgentQuota(),  # noqa: B008 (frozen dataclass)
        clock=None,  # callable -> float seconds; default time.monotonic (tests inject)
        rebuild: bool = True,  # rebuild cache + idempotency map from the log at startup
        guards: guards_mod.Catalog | None = None,  # semantic guards (Phase 10); advisory only
    ) -> None:
        if backend is None:
            from ukaidb.backend.duckdb import DuckDBBackend

            backend = DuckDBBackend()
        self.backend = backend
        self.state_dir = Path(state_dir) if state_dir is not None else Path(tempfile.mkdtemp())
        self.clock = clock or time.monotonic
        self.cache_enabled = cache_enabled
        self.derive_enabled = derive_enabled
        self.guards = guards  # settable, like derive_enabled
        self.cache_ttl_s = cache_ttl_s
        self.log = QueryLog(self.state_dir)
        self.events = EventLog(self.state_dir)
        # serializes every write call with its event so before/after tokens chain correctly
        self._wlock = threading.RLock()
        # derivation index: (core_key, snapshot ids, pool_id) -> {cache key: parsed query}.
        # Lock order: _dlock is never held while calling into the cache.
        self._dlock = threading.Lock()
        self._dindex: dict[tuple[str, tuple, str | None], dict[CacheKey, dv.Parsed]] = {}
        self._dbucket: dict[CacheKey, tuple[str, tuple, str | None]] = {}
        self.cache = ResultCache(cache_max_bytes, cache_ttl_s, self.clock, self._unindex)
        self.flights = SingleFlight()
        self.budgets = BudgetManager(default_quota, self.clock)
        self._mu = (
            threading.Lock()
        )  # guards the small maps and counters below, never held during execute
        self._sessions: dict[str, Session] = {}
        self._session_locks: dict[str, threading.Lock] = {}
        self._kill_flags: dict[str, bool] = {}
        self._idem: dict[str, dict[str, Any]] = {}
        self._counts = {"executions": 0, "cache_hits": 0, "deduped": 0, "derived": 0}
        self._seen_fp: dict[str, set[str]] = {}  # session_id -> fp_exact already run (lint)
        self._pool_expiry: dict[str, float] = {}  # pool_id -> clock() deadline (in memory only)
        self._row_counts = TableRowCounts(backend)
        lock_down = getattr(backend, "lock_down", None)
        if callable(lock_down):
            lock_down()
        if rebuild:
            self.rebuild_from_log()

    # sessions
    def session(
        self,
        agent_id: str,
        budget: Budget | None = None,
        role: Role = "reader",
        pool_id: str | None = None,
        session_id: str | None = None,
    ) -> Session:
        if pool_id is not None and pool_id not in self.backend.pools():
            raise UkaiError("unknown_pool", f"pool {pool_id} does not exist")
        kw: dict[str, Any] = {}
        if session_id is not None:
            kw["session_id"] = session_id
        s = Session(agent_id, budget=budget or Budget(), role=role, pool_id=pool_id, **kw)
        self.backend.open_session(s.session_id, s.pool_id)
        with self._mu:
            self._sessions[s.session_id] = s
            self._session_locks.setdefault(s.session_id, threading.Lock())
        return s

    def close_session(self, session: Session) -> None:
        self.backend.close_session(session.session_id)
        with self._mu:
            self._sessions.pop(session.session_id, None)
            self._session_locks.pop(session.session_id, None)
            self._kill_flags.pop(session.session_id, None)
            self._seen_fp.pop(session.session_id, None)

    def set_quota(self, agent_id: str, quota: AgentQuota) -> None:
        self.budgets.set_quota(agent_id, quota)

    # queries
    def run(
        self,
        session: Session,
        sql: str,
        params: list | None = None,
        *,
        idempotency_key: str | None = None,
        task_id: str | None = None,
        annotation: dict | None = None,
    ) -> QueryResult:
        qid = uuid.uuid4().hex
        c = _Call(
            session,
            sql,
            params,
            idempotency_key,
            qid,
            time.perf_counter(),
            {
                "ts": time.time(),
                "query_id": qid,
                "idempotency_key": idempotency_key,
                "agent_id": session.agent_id,
                "session_id": session.session_id,
                "pool_id": session.pool_id,
                "task_id": task_id,
                "sql": sql,
                "params": _params_json(params),
                "cacheable": False,
                "annotation": json.dumps(annotation, sort_keys=True)
                if annotation is not None
                else None,
            },
        )
        with self._mu:
            self._kill_flags[session.session_id] = False
        try:
            res = self._pipeline(c)
        except UkaiError as e:
            e.query_id = qid
            self._explain_sql_error(session, sql, e)
            self._log_error(c, e)
            raise
        except Exception as e:
            err = UkaiError(
                "sql_error",
                f"internal error: {type(e).__name__}: {e}",
                hint="Retry; if it persists, simplify the query.",
            )
            err.query_id = qid
            self._log_error(c, err)
            raise err from e
        c.row["duration_ms"] = res.duration_ms
        res.scorecard = self._scorecard(c, res)
        c.row["scorecard"] = json.dumps(res.scorecard) if res.scorecard is not None else None
        self._guard(c, res)
        self.log.append(c.row)
        return res

    def _explain_sql_error(self, session: Session, sql: str, e: UkaiError) -> None:
        """Phase 12A: give a sql_error structured details and a specific hint (best effort)."""
        if e.code != "sql_error" or e.details is not None:
            return
        try:
            dep = self.guards.deprecated if self.guards is not None else None
            msg, details, hint = classify_sql_error(
                e.message, sql, self.backend, session.pool_id, deprecated=dep
            )
        except Exception:
            return
        e.message, e.details = msg, details
        if hint:
            e.hint = hint

    def _guard(self, c: _Call, res: QueryResult) -> None:
        """Advisory semantic checks (never change rows, outcome or cache keys; never fail)."""
        catalog = self.guards
        if catalog is None:
            return
        t0 = time.perf_counter()
        try:
            checks = [x.to_dict() for x in guards_mod.check_sql(c.sql, catalog)]
        except Exception:  # noqa: BLE001 - a guard bug must not fail the query
            checks = []
        ms = (time.perf_counter() - t0) * 1000.0
        res.checks = checks
        res.extra["guard_ms"] = ms
        c.row["checks"] = json.dumps(checks)
        c.row["guard_ms"] = ms

    def estimate(self, session: Session, sql: str, params: list | None = None) -> dict:
        """Dry run: {fp_exact, fp_shape, est_scan_rows, scan_nodes, cached, would_admit}."""
        self._check_pool(session)
        check_safe(sql, session.pool_id)
        fp = fingerprint(sql, params)
        snaps, complete = self._snapshots(fp, session.pool_id)
        plan = plan_estimate(self.backend, sql, session.pool_id, params)
        cached = False
        if complete and fp.cacheable and self.cache_enabled:
            cached = self.cache.get(make_key(fp.exact, snaps, session.pool_id)) is not None
        return {
            "fp_exact": fp.exact,
            "fp_shape": fp.shape,
            "est_scan_rows": plan.est_rows,
            "scan_nodes": [{"table": n.table, "est_rows": n.est_rows} for n in plan.scan_nodes],
            "cached": cached,
            "would_admit": cached or self.budgets.would_admit(session, plan.est_rows),
        }

    def explain(self, session: Session, sql: str, params: list | None = None) -> dict:
        """Dry run of the run() pipeline: what run() would do with this statement now, with no
        side effects (no log row, no counters, no LRU or index changes, no single-flight
        registration, no quota debit, no repeated_query state). Safety, budget and quota
        problems are reported, not raised; only an unknown pool raises.

        Returns {safety, fp_exact, fp_shape, snapshot_ids, would_serve (cache_hit | derived |
        inflight | execute), source_query_id, est_scan_rows, scan_nodes, admission, warnings}."""
        self._check_pool(session)
        out: dict[str, Any] = {
            "safety": "ok",
            "fp_exact": None,
            "fp_shape": None,
            "snapshot_ids": {},
            "would_serve": None,
            "source_query_id": None,
            "est_scan_rows": None,
            "scan_nodes": [],
            "admission": None,
            "warnings": [],
        }
        try:
            check_safe(sql, session.pool_id)
            fp = fingerprint(sql, params)
        except UkaiError as e:
            out["safety"] = e.code
            return out
        snaps, complete = self._snapshots(fp, session.pool_id)
        out.update(fp_exact=fp.exact, fp_shape=fp.shape, snapshot_ids=snaps)
        cacheable = fp.cacheable and complete and self.cache_enabled
        key = make_key(fp.exact, snaps, session.pool_id)
        plan = None
        try:
            plan = plan_estimate(self.backend, sql, session.pool_id, params)
        except UkaiError as e:
            out.update(would_serve="execute", admission=e.code)
        if plan is not None:
            out["est_scan_rows"] = plan.est_rows
            out["scan_nodes"] = [
                {"table": n.table, "est_rows": n.est_rows} for n in plan.scan_nodes
            ]
            counts = self._row_counts.counts(snaps, session.pool_id)
            out["warnings"] = lint(query_features(sql), plan, counts, repeated=False)
            serve, source = "execute", None
            hit = self.cache.peek(key) if cacheable else None
            if hit is not None:
                serve, source = "cache_hit", hit.query_id
            else:
                derived = self._explain_derive(sql, params, fp, key, plan) if cacheable else None
                if derived is not None:
                    serve, source = "derived", derived
                else:
                    flight = self.flights.peek(key) if cacheable else None
                    if flight is not None:
                        serve, source = "inflight", flight.leader_id
            out.update(would_serve=serve, source_query_id=source, admission="admit")
            if serve == "execute":
                try:
                    self.budgets.admit(session, plan.est_rows)
                except UkaiError as e:
                    out.update(
                        admission=e.code,
                        admission_detail={"estimated": e.estimated, "budget": e.budget},
                    )
        return out

    def _explain_derive(
        self, sql: str, params: list | None, fp: Fingerprint, key: CacheKey, plan: Plan
    ) -> str | None:
        """Query id of the cached result run() would derive this query from, or None. Applies the
        same index, rule and name checks as _try_derive but computes nothing and touches nothing."""
        try:
            qp = self._analyze(sql, params)
            if qp is None or not fp.cacheable or not self.derive_enabled:
                return None
            best = self._derive_pick(qp, key, peek=True)
            if best is None:
                return None
            entry, cp, mapping = best
            names = list(plan.output_columns)
            if len(names) != len(qp.select) or not dv.usable_names(names):
                return None
            dv.build_rewrite(qp, cp, mapping, names)
            return entry.query_id
        except Exception:
            return None

    def kill(self, session: Session) -> None:
        """Interrupt the session's running statement; it fails with code 'killed'."""
        with self._mu:
            self._kill_flags[session.session_id] = True
        self.backend.interrupt(session.session_id)

    # ---- pipeline internals ----

    def _scorecard(self, c: _Call, res: QueryResult) -> dict[str, Any] | None:
        """Scorecard for a successful call; computed after the outcome is known. Never raises:
        a failure here must not turn a good result into an error."""
        try:
            s, prov = c.session, res.provenance
            with self._mu:
                seen = self._seen_fp.setdefault(s.session_id, set())
                repeated = prov.fp_exact in seen and res.replay_of is None
                seen.add(prov.fp_exact)
            plan = c.plan
            if plan is None:  # reused result: explain so lint and the estimate still apply
                try:
                    plan = plan_estimate(self.backend, c.sql, s.pool_id, c.params)
                except UkaiError:
                    plan = None
            served = {
                "executed": "fresh",
                "cache_hit": "cache",
                "deduped": "dedup",
                "derived": "derived",
            }[res.outcome]
            return build_scorecard(
                sql=c.sql,
                served_from=served,
                actual_scan_rows=res.actual_scan_rows,
                plan=plan,
                result_rows=res.table.num_rows,
                max_scan_rows=s.budget.max_scan_rows,
                table_rows=self._row_counts.counts(prov.snapshot_ids, s.pool_id),
                repeated=repeated,
            )
        except Exception:
            return None

    def _check_pool(self, session: Session) -> None:
        if session.pool_id is not None and session.pool_id not in self.backend.pools():
            raise UkaiError(
                "unknown_pool",
                f"pool {session.pool_id} does not exist",
                hint="The pool was discarded; create a new pool or use main.",
            )

    def _snapshots(self, fp: Fingerprint, pool_id: str | None) -> tuple[dict[str, str], bool]:
        """Snapshot ids of the referenced tables; complete=False if any could not be resolved."""
        snaps: dict[str, str] = {}
        complete = True
        for t in sorted(fp.tables):
            try:
                snaps[t] = self.backend.snapshot_id(t, pool_id)
            except KeyError:
                complete = False  # unknown table or CTE-shadowed name: never cache
        return snaps, complete

    def _pipeline(self, c: _Call) -> QueryResult:
        s, row = c.session, c.row
        self._check_pool(s)
        check_safe(c.sql, s.pool_id)
        fp = fingerprint(c.sql, c.params)
        row["fp_exact"], row["fp_shape"] = fp.exact, fp.shape
        snaps, complete = self._snapshots(fp, s.pool_id)
        cacheable = fp.cacheable and complete
        row["cacheable"] = cacheable
        row["snapshot_ids"] = json.dumps(snaps)
        key = make_key(fp.exact, snaps, s.pool_id)

        if c.idem_key is not None:
            replay = self._replay(c, fp)
            if replay is not None:
                return replay

        for attempt in (0, 1):
            if cacheable and self.cache_enabled:
                hit = self.cache.get(key)
                if hit is not None:
                    return self._serve(
                        c, fp, snaps, hit.table, "cache_hit", hit.query_id, hit.result_ref
                    )
                if attempt == 0 and self.derive_enabled:
                    derived = self._try_derive(c, fp, snaps, key)
                    if derived is not None:
                        return derived
            flight = None
            if cacheable and self.cache_enabled:
                leader, flight = self.flights.join_or_lead(key, c.query_id)
                if not leader:
                    flight.event.wait()
                    err = flight.error
                    if isinstance(err, UkaiError) and err.code == "sql_error":
                        raise UkaiError(err.code, err.message, err.estimated, err.budget, err.hint)
                    served = flight.result
                    if served is not None:
                        return self._serve(
                            c,
                            fp,
                            snaps,
                            served.table,
                            "deduped",
                            served.query_id,
                            served.result_ref,
                        )
                    if attempt == 0:
                        continue  # leader was rejected/killed/stale: retry once as ourselves
                    flight = None  # second miss: run solo rather than wait again
                elif self.cache_enabled:
                    hit = self.cache.get(key)  # a flight may have just completed
                    if hit is not None:
                        self.flights.finish(
                            key, flight, _Served(hit.table, hit.query_id, hit.result_ref)
                        )
                        return self._serve(
                            c, fp, snaps, hit.table, "cache_hit", hit.query_id, hit.result_ref
                        )
            return self._lead(c, fp, snaps, cacheable, key, flight)
        raise AssertionError("unreachable")  # pragma: no cover

    def _replay(self, c: _Call, fp: Fingerprint) -> QueryResult | None:
        with self._mu:
            rec = self._idem.get(c.idem_key)  # type: ignore[arg-type]
        if rec is None:
            return None
        if rec["sql"] != c.sql or rec["params"] != _params_json(c.params):
            raise UkaiError(
                "idempotency_conflict",
                f"idempotency key {c.idem_key!r} was used with different sql or params",
                hint="Use a new idempotency key for a different query.",
            )
        try:
            table = self.log.load_result(rec["result_ref"])
        except Exception:
            return None  # result file gone: fall through and recompute
        c.row["snapshot_ids"] = json.dumps(rec["snapshot_ids"])
        return self._serve(
            c,
            fp,
            rec["snapshot_ids"],
            table,
            "cache_hit",
            rec["query_id"],
            rec["result_ref"],
            replay_of=rec["query_id"],
        )

    def _check_rows(self, c: _Call, nrows: int) -> None:
        cap = c.session.budget.max_rows_returned
        if cap is not None and nrows > cap:
            c.row["result_ref"] = None
            c.row["served_from"] = None
            c.row["replay_of"] = None
            raise UkaiError(
                "result_too_large",
                f"result has {nrows} rows; the session limit is {cap}",
                estimated=nrows,
                budget=cap,
                hint="Add a LIMIT, a selective filter, or aggregate instead of returning raw rows.",
            )

    def _result(
        self,
        c: _Call,
        fp: Fingerprint,
        snaps: dict[str, str],
        table: pa.Table,
        outcome: str,
        est: int | None,
        actual: int | None,
        replay_of: str | None = None,
        **extra: Any,
    ) -> QueryResult:
        return QueryResult(
            table=table,
            outcome=outcome,  # type: ignore[arg-type]
            provenance=Provenance(c.query_id, fp.exact, dict(snaps), c.session.pool_id),
            est_scan_rows=est,
            actual_scan_rows=actual,
            duration_ms=(time.perf_counter() - c.t0) * 1000.0,
            replay_of=replay_of,
            extra=extra,
        )

    def _serve(
        self,
        c: _Call,
        fp: Fingerprint,
        snaps: dict[str, str],
        table: pa.Table,
        outcome: str,
        served_from: str,
        ref: str | None,
        replay_of: str | None = None,
    ) -> QueryResult:
        """Serve an existing result (cache hit, dedup, replay): zero budget cost."""
        c.row.update(
            outcome=outcome,
            served_from=served_from,
            result_ref=ref,
            replay_of=replay_of,
            rows_returned=table.num_rows,
        )
        self._check_rows(c, table.num_rows)
        key = {"deduped": "deduped", "derived": "derived"}.get(outcome, "cache_hits")
        with self._mu:
            self._counts[key] += 1
        self._register_idem(c, snaps, ref)
        return self._result(
            c, fp, snaps, table, outcome, None, None, replay_of, served_from=served_from
        )

    def _register_idem(self, c: _Call, snaps: dict[str, str], ref: str | None) -> None:
        if c.idem_key is None or ref is None:
            return
        with self._mu:
            self._idem.setdefault(
                c.idem_key,
                {
                    "sql": c.sql,
                    "params": _params_json(c.params),
                    "query_id": c.query_id
                    if c.row.get("outcome") == "derived"
                    else c.row.get("replay_of") or c.row.get("served_from") or c.query_id,
                    "result_ref": ref,
                    "snapshot_ids": dict(snaps),
                },
            )

    # ---- derivation cache (step 5b) ----

    def _unindex(self, key: CacheKey) -> None:
        """Cache dropped `key` (evicted, replaced, purged): forget it in the derivation index."""
        with self._dlock:
            bk = self._dbucket.pop(key, None)
            if bk is None:
                return
            bucket = self._dindex.get(bk)
            if bucket is not None:
                bucket.pop(key, None)
                if not bucket:
                    del self._dindex[bk]

    def _index(self, key: CacheKey, parsed: dv.Parsed | None) -> None:
        if parsed is None or not parsed.ok:
            return
        bk = (parsed.core_key, key[1], key[2])
        with self._dlock:
            self._dindex.setdefault(bk, {})[key] = parsed
            self._dbucket[key] = bk

    def _analyze(self, sql: str, params: list | None) -> dv.Parsed | None:
        """Derivation analysis of a query; None when derivation cannot apply to it."""
        if not (self.cache_enabled and self.derive_enabled) or params:
            return None
        try:
            p = dv.analyze(sql)
        except Exception:
            return None
        return p if p.ok else None

    def query_stats(self, by: str = "shape", since: float | None = None) -> list[dict]:
        """Per-shape (or per agent / task) summary computed from the query log only, sorted by
        calls descending. Not the in-memory counters: see stats() for those."""
        return compute_query_stats(self.log.read(), by, since)

    def _derive_pick(self, qp: dv.Parsed, key: CacheKey, peek: bool) -> Any:
        """Best cached source for deriving `qp`: (entry, parsed, mapping) with the smallest
        result, or None. With peek=True the cache and the derivation index are left untouched."""
        with self._dlock:
            cands = list(self._dindex.get((qp.core_key, key[1], key[2]), {}).items())
        best = None
        for ckey, cp in cands:
            mapping, _why = dv.check_derivable(qp, cp)
            if mapping is None:
                continue
            # the entry must still exist (and be fresh)
            entry = self.cache.peek(ckey) if peek else self.cache.get(ckey)
            if entry is None:
                if not peek:
                    self._unindex(ckey)
                continue
            if best is None or (entry.table.num_rows, entry.nbytes) < (
                best[0].table.num_rows,
                best[0].nbytes,
            ):
                best = (entry, cp, mapping)
        return best

    def _try_derive(
        self, c: _Call, fp: Fingerprint, snaps: dict[str, str], key: CacheKey
    ) -> QueryResult | None:
        """Step 5b. Returns a derived result, or None (any reason) to fall through."""
        try:
            qp = self._analyze(c.sql, c.params)
            if qp is None or not fp.cacheable:
                return None
            best = self._derive_pick(qp, key, peek=False)
            if best is None:
                return None
            entry, cp, mapping = best
            plan = plan_estimate(self.backend, c.sql, c.session.pool_id, c.params)
            names = list(plan.output_columns)
            if len(names) != len(qp.select) or not dv.usable_names(names):
                return None
            rewrite = dv.build_rewrite(qp, cp, mapping, names)
            table = self.backend.derive(dv.source_for_rewrite(entry.table), rewrite)
            if table.column_names != names:
                return None
        except Exception:
            return None  # a derive failure is never an error: execute normally
        c.plan = plan
        ref = None
        try:
            ref = self.log.write_result(c.query_id, table)
        except Exception:
            ref = None
        if self.cache.put(key, table, c.query_id, ref):
            self._index(key, qp)
        return self._serve(c, fp, snaps, table, "derived", entry.query_id, ref)

    def _lead(
        self,
        c: _Call,
        fp: Fingerprint,
        snaps: dict[str, str],
        cacheable: bool,
        key,
        flight,
    ) -> QueryResult:
        try:
            done = self._execute(c, fp, snaps, cacheable, key)
        except BaseException as e:
            if flight is not None:
                self.flights.finish(key, flight, error=e)
            raise
        if flight is not None:
            shared = _Served(done.table, c.query_id, done.result_ref) if done.stable else None
            self.flights.finish(key, flight, shared)
        est, actual = done.plan.est_rows, done.ex.actual_scan_rows
        c.row.update(
            outcome="executed",
            result_ref=done.result_ref,
            rows_returned=done.table.num_rows,
            actual_scan_rows=actual,
        )
        self._check_rows(c, done.table.num_rows)
        self._register_idem(c, snaps, done.result_ref)
        return self._result(
            c, fp, snaps, done.table, "executed", est, actual, exec_ms=done.ex.duration_ms
        )

    def _execute(
        self, c: _Call, fp: Fingerprint, snaps: dict[str, str], cacheable: bool, key
    ) -> _Executed:
        s, row = c.session, c.row
        plan = plan_estimate(self.backend, c.sql, s.pool_id, c.params)
        c.plan = plan
        row["est_scan_rows"], row["est_bytes"] = plan.est_rows, plan.est_bytes
        self.budgets.admit(s, plan.est_rows)
        try:
            ex = self._run_backend(c)
        except UkaiError as e:
            if e.code in ("killed", "killed_wall_time"):
                self.budgets.debit(s.agent_id, plan.est_rows)  # the work was consumed
            raise
        stable = False
        if cacheable:
            after, complete = self._snapshots(fp, s.pool_id)
            stable = complete and after == snaps
        ref = None
        try:
            ref = self.log.write_result(c.query_id, ex.table)
        except Exception:
            ref = None  # result still returned; it just cannot be replayed or rebuilt
        actual = ex.actual_scan_rows
        self.budgets.debit(s.agent_id, plan.est_rows if actual is None else actual)
        if stable and self.cache_enabled:
            if self.cache.put(key, ex.table, c.query_id, ref):
                self._index(key, self._analyze(c.sql, c.params))
        return _Executed(ex.table, ex, plan, ref, stable)

    def _session_lock(self, sid: str) -> threading.Lock:
        with self._mu:
            return self._session_locks.setdefault(sid, threading.Lock())

    def _run_backend(self, c: _Call) -> ExecResult:
        s = c.session
        sid = s.session_id
        max_ms = s.budget.max_wall_ms
        with self._session_lock(sid):  # one statement at a time per session
            watch = _Watch()
            timer = None
            if max_ms is not None:
                timer = threading.Timer(max_ms / 1000.0, self._fire, (watch, sid))
                timer.daemon = True
                timer.start()
            t0 = time.perf_counter()
            interrupted: Interrupted | None = None
            sql_err: BackendSQLError | None = None
            ex: ExecResult | None = None
            if self._killed(sid):  # kill() landed before the statement started
                watch.done = True
                if timer is not None:
                    timer.cancel()
                raise self._killed_error()
            with self._mu:
                self._counts["executions"] += 1
            try:
                ex = self.backend.execute(sid, c.sql, c.params)
            except Interrupted as e:
                interrupted = e
            except BackendSQLError as e:
                sql_err = e
            finally:
                with watch.lock:
                    watch.done = True
                if timer is not None:
                    timer.cancel()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if max_ms is not None and (watch.fired or elapsed_ms > max_ms):
            raise UkaiError(
                "killed_wall_time",
                f"statement exceeded the wall-time limit of {max_ms} ms",
                estimated=int(elapsed_ms),
                budget=max_ms,
                hint="Add a selective filter, avoid cross joins, or raise max_wall_ms.",
            )
        if interrupted is not None:
            raise self._killed_error()
        if sql_err is not None:
            raise UkaiError(
                "sql_error", str(sql_err), hint="Fix the SQL: check table and column names."
            )
        if self._killed(sid):  # kill() arrived while running: discard the result
            raise self._killed_error()
        assert ex is not None
        return ex

    def _killed(self, sid: str) -> bool:
        with self._mu:
            return self._kill_flags.get(sid, False)

    @staticmethod
    def _killed_error() -> UkaiError:
        return UkaiError(
            "killed",
            "statement was killed",
            hint="The statement was cancelled by a kill request.",
        )

    def _fire(self, watch: _Watch, sid: str) -> None:
        with watch.lock:
            if watch.done:
                return
            watch.fired = True
            self.backend.interrupt(sid)

    def _log_error(self, c: _Call, e: UkaiError) -> None:
        c.row["outcome"] = _OUTCOME_BY_CODE[e.code]
        c.row["error_code"] = e.code
        c.row["duration_ms"] = (time.perf_counter() - c.t0) * 1000.0
        self.log.append(c.row)

    # write events (Phase 7): one event_id per write call, rows appended only after success
    def _tok(self, table: str, pool: str | None = None) -> str | None:
        try:
            return self.backend.snapshot_id(table, pool)
        except Exception:
            return None

    def _main_tokens(self) -> dict[str, str]:
        out = {}
        for t in sorted(self.backend.tables()):
            tok = self._tok(t)
            if tok is not None:
                out[t] = tok
        return out

    def _emit(
        self, kind: str, rows: list[dict[str, Any]], agent_id: str | None = None
    ) -> str | None:
        """Append `rows` to the event log under one fresh event_id; returns it (None if empty)."""
        if not rows:
            return None
        eid = uuid.uuid4().hex
        ts = time.time()
        self.events.append(
            [{**r, "ts": ts, "event_id": eid, "kind": kind, "agent_id": agent_id} for r in rows]
        )
        return eid

    def read_events(self) -> list[dict]:
        return self.events.read()

    def provenance(self) -> ProvenanceGraph:
        """The provenance graph, rebuilt from the query log and the event log."""
        return ProvenanceGraph(self.log.read(), self.events.read())

    # admin data (bumps snapshots)
    def load_table(self, name: str, data: pa.Table) -> None:
        t = name.lower()
        with self._wlock:
            before = self._tok(t)
            self.backend.load_table(name, data)
            self._emit(
                "load_table",
                [
                    {
                        "table": t,
                        "before_token": before,
                        "after_token": self._tok(t),
                        "rows": data.num_rows,
                    }
                ],
            )

    def append(self, name: str, data: pa.Table) -> None:
        t = name.lower()
        with self._wlock:
            before = self._tok(t)
            self.backend.append(name, data)
            self._emit(
                "append",
                [
                    {
                        "table": t,
                        "before_token": before,
                        "after_token": self._tok(t),
                        "rows": data.num_rows,
                    }
                ],
            )

    # pools
    def create_pool(
        self,
        name: str,
        parent: str | None = None,
        ttl_s: float | None = None,
        *,
        agent_id: str | None = None,
    ) -> str:
        """Create a pool pinned to main's current state, or to `parent`'s state (nested pool).
        ttl_s: gc() discards the pool once the engine clock passes creation + ttl_s (the deadline
        is kept in memory only, so it does not survive a restart)."""
        pool_id = re.sub("[^a-z0-9_]", "_", name.lower())[:20] + "_" + uuid.uuid4().hex[:6]
        with self._wlock:
            try:
                self.backend.create_pool(pool_id, parent)
            except KeyError as e:
                raise UkaiError("unknown_pool", f"pool {parent} does not exist") from e
            except NotImplementedError as e:
                raise UkaiError(
                    "forbidden_statement", str(e), hint="This backend has no nested pools."
                ) from e
            if parent is None:
                pinned = self._main_tokens()
            else:
                pinned = {}
                for t in sorted(self.backend.tables()):
                    tok = self._tok(t, parent)
                    if tok is not None:
                        pinned[t] = tok
            self._emit(
                "create_pool",
                [
                    {
                        "pool_id": pool_id,
                        "parent_pool": parent,
                        "pinned_tokens": pinned,
                        "details": {"name": name, "ttl_s": ttl_s},
                    }
                ],
                agent_id,
            )
        if ttl_s is not None:
            with self._mu:
                self._pool_expiry[pool_id] = self.clock() + ttl_s
        return pool_id

    def _discard(self, pool_id: str) -> None:
        self.backend.discard_pool(pool_id)
        self.cache.purge_pool(pool_id)  # drops the derivation index entries too
        with self._mu:
            self._pool_expiry.pop(pool_id, None)

    def discard_pool(self, pool_id: str, *, agent_id: str | None = None) -> None:
        with self._wlock:
            existed = pool_id in self.backend.pools()
            self._discard(pool_id)
            if existed:
                self._emit("discard_pool", [{"pool_id": pool_id}], agent_id)

    def gc(self, *, agent_id: str | None = None) -> list[str]:
        """Discard pools whose TTL has passed; returns their ids (one gc event, one row each)."""
        now = self.clock()
        with self._mu:
            due = sorted(p for p, deadline in self._pool_expiry.items() if deadline <= now)
        gone = []
        with self._wlock:
            live = set(self.backend.pools())
            for pool_id in due:
                if pool_id in live:
                    self._discard(pool_id)
                    gone.append(pool_id)
                else:
                    with self._mu:
                        self._pool_expiry.pop(pool_id, None)
            self._emit("gc", [{"pool_id": p} for p in gone], agent_id)
        return gone

    def _writer_pool(self, session: Session, what: str) -> str:
        if session.role != "writer" or session.pool_id is None:
            raise UkaiError(
                "forbidden_statement",
                f"{what} requires a writer session bound to a pool",
                hint="Open a session with role='writer' and a pool_id.",
            )
        self._check_pool(session)
        return session.pool_id

    def _pool_op(self, pool_id: str, table: str, fn: Any) -> Any:
        """Run a backend pool write; map its errors to UkaiError and drop the pool's cache."""
        try:
            return fn()
        except KeyError as e:
            raise UkaiError(
                "sql_error", f"unknown table {table}", hint="Write an existing table."
            ) from e
        except BackendSQLError as e:
            raise UkaiError("sql_error", str(e), hint="Fix the SQL expression.") from e
        except NotImplementedError as e:
            raise UkaiError(
                "forbidden_statement", str(e), hint="This backend has append-only pools."
            ) from e
        finally:
            self.cache.purge_pool(pool_id)  # old snapshots can never match again

    def _pool_write_event(
        self,
        session: Session,
        kind: str,
        pool_id: str,
        table: str,
        fn: Any,
        details: dict[str, Any] | None = None,
    ) -> Any:
        """Run one pool write under the write lock and log its event (only if it succeeded)."""
        t = table.lower()
        with self._wlock:
            before = self._tok(t, pool_id)
            out = self._pool_op(pool_id, table, fn)
            n = out if isinstance(out, int) else None
            self._emit(
                kind,
                [
                    {
                        "pool_id": pool_id,
                        "table": t,
                        "before_token": before,
                        "after_token": self._tok(t, pool_id),
                        "rows": n,
                        "details": {"session_id": session.session_id, **(details or {})},
                    }
                ],
                session.agent_id,
            )
        return out

    def pool_write(self, session: Session, table: str, data: pa.Table) -> None:
        """Append to the session's pool delta. Requires role 'writer' and a pool session."""
        pool_id = self._writer_pool(session, "pool_write")

        def go() -> int:
            self.backend.pool_append(pool_id, table, data)
            return data.num_rows

        self._pool_write_event(session, "pool_append", pool_id, table, go)

    def pool_delete(self, session: Session, table: str, where: str) -> int:
        """Delete the rows of `table` matching `where` from the session's pool; returns the
        number of rows deleted. The predicate is validated as a plain expression first."""
        pool_id = self._writer_pool(session, "pool_delete")
        pred = validate_where(table.lower(), where, pool_id)
        return self._pool_write_event(
            session,
            "pool_delete",
            pool_id,
            table,
            lambda: self.backend.pool_delete(pool_id, table, pred),
            {"where": where},
        )

    def pool_update(self, session: Session, table: str, set: str, where: str) -> int:  # noqa: A002
        """Update rows of `table` matching `where` in the session's pool: `set` is
        "col = expr, ..."; returns the number of rows updated (delete + append underneath)."""
        pool_id = self._writer_pool(session, "pool_update")
        pairs = parse_assignments(table.lower(), set, pool_id)
        pred = validate_where(table.lower(), where, pool_id)
        return self._pool_write_event(
            session,
            "pool_update",
            pool_id,
            table,
            lambda: self.backend.pool_update(pool_id, table, pairs, pred),
            {"set": set, "where": where},
        )

    def diff_pool(self, pool_id: str, table: str) -> dict[str, pa.Table]:
        """{"added": rows the pool added, "removed": pinned base rows the pool deleted}."""
        try:
            return self.backend.pool_diff(pool_id, table)
        except KeyError as e:
            raise UkaiError("unknown_pool", f"pool {pool_id} or table {table} not found") from e
        except BackendSQLError as e:
            raise UkaiError("sql_error", str(e)) from e
        except NotImplementedError as e:
            raise UkaiError("forbidden_statement", str(e)) from e

    _POLICIES = ("abort", "skip_delete_missing")

    @classmethod
    def _skip(cls, on_conflict: str) -> bool:
        if on_conflict not in cls._POLICIES:
            raise ValueError(f"on_conflict must be one of {cls._POLICIES}, got {on_conflict!r}")
        return on_conflict == "skip_delete_missing"

    @staticmethod
    def _conflict_error(e: MergeConflict, skip: bool, rebase: bool) -> UkaiError:
        counts = e.report.get("conflicts", {})
        parts = []
        if e.report.get("moved_tables") and not rebase:
            parts.append(
                "Call rebase_pool to re-pin to current main (keeping your changes), "
                "then merge again."
            )
        if counts:
            if set(counts) == {"delete_missing"} and not skip:
                parts.append(
                    "The rows you deleted are already gone from main; pass "
                    "on_conflict='skip_delete_missing' to drop those deletes."
                )
            else:
                parts.append(
                    "Rows you changed were changed or deleted in main; discard the pool "
                    "or redo the conflicting change on current main."
                )
        return UkaiError(
            "merge_conflict",
            str(e),
            hint=" ".join(parts) or "Discard the pool or redo the change.",
            details=e.report,
        )

    def merge_pool(
        self, pool_id: str, *, agent_id: str | None = None, on_conflict: str = "abort"
    ) -> dict:
        """Apply the pool's changes to main in one transaction and close the pool. Raises
        merge_conflict (nothing applied, no event) if a written table changed in main since
        pinning or a row-level conflict is found; on_conflict="skip_delete_missing" drops
        deletes of rows main already deleted (counted in the event details)."""
        skip = self._skip(on_conflict)
        with self._wlock:
            before = self._main_tokens()
            try:
                tables = self.backend.pool_merge(pool_id, skip)
            except KeyError as e:
                raise UkaiError("unknown_pool", f"pool {pool_id} does not exist") from e
            except MergeConflict as e:
                raise self._conflict_error(e, skip, rebase=False) from e
            except BackendSQLError as e:
                raise UkaiError("sql_error", str(e)) from e
            except NotImplementedError as e:
                raise UkaiError("forbidden_statement", str(e)) from e
            self.cache.purge_pool(pool_id)
            with self._mu:
                self._pool_expiry.pop(pool_id, None)
            rows = [
                {
                    "pool_id": pool_id,
                    "table": t,
                    "before_token": before.get(t),
                    "after_token": self._tok(t),
                    "rows": int(c.get("added", 0)) + int(c.get("removed", 0)),
                    "details": dict(c),
                }
                for t, c in sorted(tables.items())
            ]
            self._emit("merge", rows or [{"pool_id": pool_id}], agent_id)
        # main snapshot ids moved, so main cache entries are stale
        return {
            "tables": {t: {k: v for k, v in c.items() if k != "skipped"} for t, c in tables.items()}
        }

    def rebase_pool(
        self, pool_id: str, *, agent_id: str | None = None, on_conflict: str = "abort"
    ) -> None:
        """Re-pin the pool to current main, keeping its delta and tombstones. Raises
        merge_conflict (nothing changed, no event) on a row-level conflict: a row the pool
        deleted or updated was changed or deleted in main."""
        skip = self._skip(on_conflict)
        with self._wlock:
            names = sorted(self.backend.tables())
            before = {t: self._tok(t, pool_id) for t in names}
            try:
                skipped = self.backend.pool_rebase(pool_id, skip)
            except KeyError as e:
                raise UkaiError("unknown_pool", f"pool {pool_id} does not exist") from e
            except MergeConflict as e:
                raise self._conflict_error(e, skip, rebase=True) from e
            except BackendSQLError as e:
                raise UkaiError("sql_error", str(e)) from e
            except NotImplementedError as e:
                raise UkaiError("forbidden_statement", str(e)) from e
            finally:
                self.cache.purge_pool(pool_id)
            pinned = self._main_tokens()
            rows = []
            for t in names:
                after = self._tok(t, pool_id)
                if after != before[t]:
                    row: dict[str, Any] = {
                        "pool_id": pool_id,
                        "table": t,
                        "before_token": before[t],
                        "after_token": after,
                        "pinned_tokens": pinned,
                    }
                    if t in skipped:
                        row["details"] = dict(skipped[t])
                    rows.append(row)
            self._emit("rebase", rows or [{"pool_id": pool_id, "pinned_tokens": pinned}], agent_id)

    def check_pool(self, pool_id: str, on_conflict: str = "abort") -> dict:
        """Dry run of merge and rebase: {"mergeable", "rebase_ok", moved_tables, conflicts, rows}.
        Changes nothing and writes no event. rebase_ok: no row conflicts left under the policy;
        mergeable: rebase_ok and no written table moved in main."""
        skip = self._skip(on_conflict)
        try:
            rep = self.backend.pool_check(pool_id, skip)
        except KeyError as e:
            raise UkaiError("unknown_pool", f"pool {pool_id} does not exist") from e
        except BackendSQLError as e:
            raise UkaiError("sql_error", str(e)) from e
        except NotImplementedError as e:
            raise UkaiError("forbidden_statement", str(e)) from e
        ok = not rep["conflicts"]
        return {"mergeable": ok and not rep["moved_tables"], "rebase_ok": ok, **rep}

    def compare(self, session: Session, sql: str, pools: list[str | None]) -> pa.Table:
        """Run `sql` against each pool (None = main) through run() and union the results with
        a leading `pool` column ("main" for None). Uses the caller's agent id and budget."""
        parts: list[pa.Table] = []
        for pool_id in pools:
            s = self.session(session.agent_id, session.budget, pool_id=pool_id)
            try:
                res = self.run(s, sql)
            finally:
                self.close_session(s)
            label = pool_id if pool_id is not None else "main"
            t = res.table
            col = pa.array([label] * t.num_rows, type=pa.string())
            parts.append(t.add_column(0, "pool", col))
        if not parts:
            return pa.table({"pool": pa.array([], type=pa.string())})
        return pa.concat_tables(parts, promote_options="permissive")

    # log
    def read_log(self) -> list[dict]:
        return self.log.read()

    def rebuild_from_log(self) -> int:
        """Reload cache entries whose snapshots are still current; return count loaded."""
        loaded = 0
        pools = set(self.backend.pools())
        now_wall, now_clock = time.time(), self.clock()
        for r in self.log.read():
            try:
                if r.get("outcome") not in _SUCCESS or not r.get("result_ref"):
                    continue
                snaps = json.loads(r["snapshot_ids"]) if r.get("snapshot_ids") else {}
                if r.get("idempotency_key") is not None:
                    self._idem.setdefault(
                        r["idempotency_key"],
                        {
                            "sql": r["sql"],
                            "params": r.get("params"),
                            "query_id": r["query_id"]
                            if r["outcome"] == "derived"
                            else r.get("replay_of") or r.get("served_from") or r["query_id"],
                            "result_ref": r["result_ref"],
                            "snapshot_ids": snaps,
                        },
                    )
                if (
                    r["outcome"] not in ("executed", "derived")
                    or not r.get("cacheable")
                    or not self.cache_enabled
                ):
                    continue
                pool = r.get("pool_id")
                age = now_wall - r["ts"]
                if age > self.cache_ttl_s or (pool is not None and pool not in pools):
                    continue
                if any(self._current_id(t, pool) != v for t, v in snaps.items()):
                    continue
                table = self.log.load_result(r["result_ref"])
                key = make_key(r["fp_exact"], snaps, pool)
                if self.cache.put(key, table, r["query_id"], r["result_ref"], now_clock - age):
                    loaded += 1
                    self._index(
                        key,
                        self._analyze(
                            r["sql"], json.loads(r["params"]) if r.get("params") else None
                        ),
                    )
            except Exception:
                continue  # unreadable file or malformed row: skip, never fatal
        return loaded

    def _current_id(self, table: str, pool: str | None) -> str | None:
        try:
            return self.backend.snapshot_id(table, pool)
        except KeyError:
            return None

    def stats(self) -> dict:
        """{cache_entries, cache_bytes, executions, cache_hits, deduped, derived}."""
        entries, nbytes = self.cache.stats()
        with self._mu:
            counts = dict(self._counts)
        return {"cache_entries": entries, "cache_bytes": nbytes, **counts}

    def close(self) -> None:
        with self._mu:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            try:
                self.backend.close_session(s.session_id)
            except Exception:
                pass
        self.backend.close()
        self.log.close()
        self.events.close()
