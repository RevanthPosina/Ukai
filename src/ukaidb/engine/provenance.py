"""Provenance graph over the query log and the event log (Phase 7). Pure Python.

Coarse, query-level provenance (which snapshots a result read, which write replaced them), not
tuple-level. The graph is rebuilt from the two logs and holds no other state; building it and
every traversal are linear in the log size.

Node ids: query = its query_id; snapshot = the backend snapshot id (`table@token`, or
`<base>+<pool>@token`); pool/event/agent/task = `pool:<id>` / `event:<id>` / `agent:<id>` /
`task:<id>`. Edges (src, dst, kind, event_id): served_from, read, by, for, in (query ->
query/snapshot/agent/task/pool); next (snapshot -> snapshot, labelled with the event);
pinned_at (pool -> snapshot, labelled); child_of (pool -> pool); merged (event -> pool).

A pool snapshot id embeds the snapshot the pool is pinned to: `trips@m+pool@t` is pinned to main
snapshot `trips@m`, and a nested pool's id `trips@m+parent@p+child@c` to the parent's snapshot
`trips@m+parent@p`. impact() uses this to find "pinned" queries without timestamps.
"""

from __future__ import annotations

import json
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from ukaidb.engine.events import read_jsonl

_SERVED = ("executed", "cache_hit", "deduped", "derived")  # outcomes that produced a result
NODE_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("kind", pa.string()),
        ("pool_id", pa.string()),
        ("agent_id", pa.string()),
        ("task_id", pa.string()),
        ("ts", pa.float64()),
    ]
)
EDGE_SCHEMA = pa.schema(
    [
        ("src", pa.string()),
        ("dst", pa.string()),
        ("kind", pa.string()),
        ("event_id", pa.string()),
    ]
)


def _snaps(row: dict[str, Any]) -> dict[str, str]:
    raw = row.get("snapshot_ids")
    if not raw:
        return {}
    try:
        out = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (ValueError, TypeError):
        return {}
    return out if isinstance(out, dict) else {}


def _prefixes(snapshot: str) -> list[str]:
    """Proper prefixes of a pool snapshot id: the snapshots it is pinned to (root first)."""
    parts = snapshot.split("+")
    return ["+".join(parts[:k]) for k in range(1, len(parts))]


class Provenance:
    def __init__(self, query_rows: list[dict[str, Any]], event_rows: list[dict[str, Any]]) -> None:
        self._nodes: dict[str, tuple] = {}
        self._edges: set[tuple[str, str, str, str | None]] = set()
        self._q: dict[str, dict[str, Any]] = {}  # query_id -> row
        self._order: list[str] = []  # query ids in log order
        self._pos: dict[str, int] = {}  # query_id -> position in the query log
        self._answered = 0  # queries that produced a result
        self._readers: dict[str, list[str]] = defaultdict(list)  # snapshot -> serving queries
        self._pinned_idx: dict[str, list[str]] = defaultdict(list)  # base snapshot -> pool queries
        self._served_by: dict[str, list[str]] = defaultdict(list)  # source -> queries served
        self._events: dict[str, list[dict[str, Any]]] = {}  # event_id -> rows
        self._ev_pos: dict[str, int] = {}  # event_id -> position in the log
        self._superseded: dict[str, list[str]] = defaultdict(list)  # event_id -> old snapshots
        self._superseded_by: dict[str, str] = {}  # old snapshot -> event_id (first)
        self._produced_by: dict[str, dict[str, Any]] = {}  # new snapshot -> event row
        self._create_event: dict[str, str] = {}  # pool_id -> create_pool event_id
        self._build(query_rows, event_rows)

    @classmethod
    def from_state_dir(cls, state_dir: str | Path) -> Provenance:
        d = Path(state_dir)
        return cls(read_jsonl(d / "query_log.jsonl"), read_jsonl(d / "events.jsonl"))

    # ---- build ----

    def _node(self, nid: str, kind: str, pool=None, agent=None, task=None, ts=None) -> None:
        self._nodes.setdefault(nid, (nid, kind, pool, agent, task, ts))

    def _edge(self, src: str, dst: str, kind: str, event_id: str | None = None) -> None:
        self._edges.add((src, dst, kind, event_id))

    def _build(self, query_rows: list[dict[str, Any]], event_rows: list[dict[str, Any]]) -> None:
        for i, r in enumerate(event_rows):
            eid = r.get("event_id")
            if not eid:
                continue
            first = eid not in self._events
            self._events.setdefault(eid, []).append(r)
            if first:
                self._ev_pos[eid] = i
            kind, pool, ts = r.get("kind"), r.get("pool_id"), r.get("ts")
            self._node(f"event:{eid}", "event", pool, r.get("agent_id"), None, ts)
            if pool is not None:
                self._node(f"pool:{pool}", "pool", pool)
            before, after = r.get("before_token"), r.get("after_token")
            if after:
                self._node(after, "snapshot", None, None, None, ts)
                self._produced_by.setdefault(after, r)
            if before:
                self._node(before, "snapshot")
            if before and after and before != after:
                self._edge(before, after, "next", eid)
                self._superseded[eid].append(before)
                self._superseded_by.setdefault(before, eid)
            if kind == "create_pool" and pool is not None:
                self._create_event.setdefault(pool, eid)
            if r.get("parent_pool") and pool is not None:
                self._node(f"pool:{r['parent_pool']}", "pool", r["parent_pool"])
                self._edge(f"pool:{pool}", f"pool:{r['parent_pool']}", "child_of")
            for tok in (r.get("pinned_tokens") or {}).values():
                self._node(tok, "snapshot")
                self._edge(f"pool:{pool}", tok, "pinned_at", eid)
            if kind == "merge" and pool is not None:
                self._edge(f"event:{eid}", f"pool:{pool}", "merged", eid)

        for r in query_rows:
            qid = r.get("query_id")
            if not qid:
                continue
            self._q[qid] = r
            self._pos[qid] = len(self._order)
            self._order.append(qid)
            pool, agent, task = r.get("pool_id"), r.get("agent_id"), r.get("task_id")
            self._node(qid, "query", pool, agent, task, r.get("ts"))
            if agent is not None:
                self._node(f"agent:{agent}", "agent", None, agent)
                self._edge(qid, f"agent:{agent}", "by")
            if task is not None:
                self._node(f"task:{task}", "task", None, None, task)
                self._edge(qid, f"task:{task}", "for")
            if pool is not None:
                self._node(f"pool:{pool}", "pool", pool)
                self._edge(qid, f"pool:{pool}", "in")
            src = r.get("served_from") or r.get("replay_of")
            if src:
                self._edge(qid, src, "served_from")
                self._served_by[src].append(qid)
            if r.get("outcome") not in _SERVED:
                continue
            self._answered += 1
            for snap in _snaps(r).values():
                self._node(snap, "snapshot")
                self._edge(qid, snap, "read")
                self._readers[snap].append(qid)
                if pool is not None:
                    for base in _prefixes(snap):
                        self._pinned_idx[base].append(qid)

    # ---- graph views ----

    def node_set(self) -> set[tuple]:
        return set(self._nodes.values())

    def edge_set(self) -> set[tuple[str, str, str, str | None]]:
        return set(self._edges)

    def export(self, directory: str | Path) -> dict[str, str]:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        nodes = sorted(self._nodes.values(), key=lambda n: (n[1], n[0]))
        edges = sorted(self._edges, key=lambda e: (e[2], e[0], e[1], e[3] or ""))
        nt = pa.table(
            {name: [n[i] for n in nodes] for i, name in enumerate(NODE_SCHEMA.names)},
            schema=NODE_SCHEMA,
        )
        et = pa.table(
            {name: [e[i] for e in edges] for i, name in enumerate(EDGE_SCHEMA.names)},
            schema=EDGE_SCHEMA,
        )
        paths = {"nodes": str(d / "nodes.parquet"), "edges": str(d / "edges.parquet")}
        pq.write_table(nt, paths["nodes"])
        pq.write_table(et, paths["edges"])
        return paths

    # ---- queries ----

    def _need(self, qid: str) -> dict[str, Any]:
        row = self._q.get(qid)
        if row is None:
            raise KeyError(f"unknown query id {qid}")
        return row

    def _chain(self, qid: str) -> list[str]:
        chain, seen = [qid], {qid}
        cur = self._q.get(qid)
        while cur is not None:
            nxt = cur.get("served_from") or cur.get("replay_of")
            if not nxt or nxt in seen:
                break
            chain.append(nxt)
            seen.add(nxt)
            cur = self._q.get(nxt)
        return chain

    def _snapshot_events(self, snap: str, out: set[str]) -> None:
        """Every event on the chain of tokens leading to `snap` (and to what it is pinned to)."""
        for s in [snap, *reversed(_prefixes(snap))]:
            seen: set[str] = set()
            while s and s not in seen:
                seen.add(s)
                ev = self._produced_by.get(s)
                if ev is None:
                    break
                out.add(ev["event_id"])
                s = ev.get("before_token") or ""

    def lineage(self, query_id: str) -> dict[str, Any]:
        """{source, chain, snapshots, events}: the executed query behind this answer, the served
        chain down to it, the snapshots it read and the write events behind those snapshots."""
        self._need(query_id)
        chain = self._chain(query_id)
        source = chain[-1]
        row = self._q.get(source) or self._q[query_id]
        snaps = _snaps(row)
        evs: set[str] = set()
        for snap in snaps.values():
            self._snapshot_events(snap, evs)
        pool = row.get("pool_id")
        if pool is not None and pool in self._create_event:
            evs.add(self._create_event[pool])
        events = sorted(evs, key=lambda e: self._ev_pos.get(e, 0))
        return {"source": source, "chain": chain, "snapshots": snaps, "events": events}

    def why_invalidated(self, query_id: str) -> list[str]:
        """Events that superseded a snapshot this query's source read, in log order. Empty when
        every snapshot is still current."""
        self._need(query_id)
        row = self._q.get(self._chain(query_id)[-1]) or self._q[query_id]
        evs = {self._superseded_by[s] for s in _snaps(row).values() if s in self._superseded_by}
        return sorted(evs, key=lambda e: self._ev_pos.get(e, 0))

    def impact(self, event_id: str) -> dict[str, Any]:
        """Queries affected by the snapshots this event superseded.

        stale: queries that read a superseded snapshot, plus every query served from one of them
        (transitively). pinned: pool queries whose pinned base snapshot was superseded (stale by
        design). Both lists are in log order. by_agent / by_task group them.
        """
        if event_id not in self._events:
            raise KeyError(f"unknown event id {event_id}")
        return self.impact_of_snapshots(self._superseded.get(event_id, []), event_id)

    def impact_of_snapshots(self, old: list[str], event_id: str | None = None) -> dict[str, Any]:
        """impact() for an explicit set of superseded snapshots (no event needed)."""
        stale: set[str] = set()
        todo: deque[str] = deque()
        for s in old:
            for q in self._readers.get(s, ()):
                if q not in stale:
                    stale.add(q)
                    todo.append(q)
        while todo:
            for q in self._served_by.get(todo.popleft(), ()):
                if q not in stale:
                    stale.add(q)
                    todo.append(q)
        pinned = {q for s in old for q in self._pinned_idx.get(s, ())} - stale
        stale_l = sorted(stale, key=self._pos.__getitem__)
        pinned_l = sorted(pinned, key=self._pos.__getitem__)
        by_agent: dict[str, dict[str, list[str]]] = {}
        by_task: dict[str, dict[str, list[str]]] = {}
        for label, qs in (("stale", stale_l), ("pinned", pinned_l)):
            for q in qs:
                r = self._q[q]
                for grp, key in (
                    (by_agent, str(r.get("agent_id"))),
                    (by_task, str(r.get("task_id") or "none")),
                ):
                    grp.setdefault(key, {"stale": [], "pinned": []})[label].append(q)
        return {
            "event_id": event_id,
            "superseded": list(old),
            "stale": stale_l,
            "pinned": pinned_l,
            "by_agent": by_agent,
            "by_task": by_task,
            "unaffected": max(self._answered - len(stale_l) - len(pinned_l), 0),
        }

    def query_row(self, query_id: str) -> dict[str, Any]:
        return self._need(query_id)

    def event_rows(self, event_id: str) -> list[dict[str, Any]]:
        return list(self._events.get(event_id, []))

    def query_ids(self) -> list[str]:
        return list(self._order)
