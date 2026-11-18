"""ScriptedAgent: an offline, deterministic SIMULATED agent (no LLM involved).

It replays an exploration pattern typical of LLM agents (schema, peek, count, a few probes,
the reference query, sometimes a re-check) so cache and dedup behaviour can be measured
without API spend. Every number it produces is SIMULATED, never evidence of real agent
behaviour.
"""

from __future__ import annotations

import random
import re
from typing import Any

from ukaidb.agents.base import AgentRun
from ukaidb.agents.tools import ToolBox

LABEL = "SIMULATED"
_NUMERIC = ("int", "float", "double", "decimal")


def _recase(sql: str, rng: random.Random) -> str:
    """Same query, different whitespace and keyword casing (outside string literals)."""
    parts = re.split(r"('(?:[^']|'')*')", sql)
    out = []
    for i, p in enumerate(parts):
        if i % 2 == 1:
            out.append(p)
            continue
        p = re.sub(
            r"\b(select|from|where|group by|order by|limit|having|join|on|and|or|as)\b",
            lambda m: m.group(1).upper() if rng.random() < 0.5 else m.group(1).lower(),
            p,
            flags=re.I,
        )
        out.append(re.sub(r"\s+", lambda m: " " * rng.randint(1, 2), p))
    return "".join(out).strip() + " "


def _q(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


class ScriptedAgent:
    simulated = True
    label = LABEL

    def __init__(self, seed: int = 0) -> None:
        self.seed = seed

    def solve(
        self,
        task_question: str,
        toolbox: ToolBox,
        task_id: str | None = None,
        *,
        task: dict[str, Any] | None = None,
    ) -> AgentRun:
        toolbox.task_id = task_id
        rng = random.Random(f"{self.seed}:{task_id}")  # independent of thread scheduling
        run = AgentRun(None, False, 0, 0, 0, "error", 0, simulated=True)
        q0 = toolbox.queries
        ref = (task or {}).get("reference_sql")
        if not ref:
            run.error = "ScriptedAgent needs task['reference_sql']"
            return run

        schema = toolbox.schema()
        run.turns += 1
        tables = schema["tables"]
        if not tables:
            run.error = "no tables"
            return run
        used = [t for t in tables if re.search(rf"\b{re.escape(t['name'])}\b", ref, re.I)]
        tbl = (used or tables)[0]
        name = _q(tbl["name"])
        cols = tbl["columns"]

        steps = [f"SELECT * FROM {name} LIMIT 5", f"SELECT count(*) FROM {name}"]
        for _ in range(rng.randint(0, 2)):
            c = rng.choice(cols)
            if rng.random() < 0.5:
                steps.append(f"SELECT DISTINCT {_q(c['name'])} FROM {name} LIMIT 20")
            else:
                nums = [x for x in cols if any(k in x["type"] for k in _NUMERIC)]
                n = rng.choice(nums or cols)
                steps.append(f"SELECT min({_q(n['name'])}), max({_q(n['name'])}) FROM {name}")
        steps.append(ref)
        recheck = rng.random() < 0.3
        if recheck:
            steps.append(_recase(ref, rng))

        last: dict[str, Any] = {"status": "error"}
        for sql in steps:
            last = toolbox.run_query(sql)  # the final step is the answer query
            run.turns += 1
        run.queries = toolbox.queries - q0
        if last["status"] != "ok":
            run.error = "reference query failed: " + str(last.get("error"))
            return run
        rows = last["rows"]
        run.answer = rows[0][0] if len(rows) == 1 and len(rows[0]) == 1 else rows
        run.submitted, run.stop = True, "submitted"
        run.turns += 1
        return run
