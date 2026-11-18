"""Condition S in the harness (scorecard + prompt line) and the warning rows in the report."""

from __future__ import annotations

import json
from types import SimpleNamespace

from tests.test_harness import TASKS, Verdict, engine_factory, stub_check
from ukaidb.agents.base import AgentRun
from ukaidb.agents.claude_agent import (
    SCORECARD_PROMPT_LINE,
    SYSTEM_PROMPT,
    ClaudeAgent,
    system_prompt,
)
from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.bench import harness


def _bench(tmp_path, conds, agent_factory=None, **kw):
    return harness.run_benchmark(
        TASKS,
        agent_kind="scripted",
        model=None,
        conditions=list(conds),
        seeds=1,
        workers=2,
        out_dir=tmp_path,
        engine_factory=engine_factory,
        agent_factory=agent_factory or (lambda seed: lambda: ScriptedAgent(seed)),
        row_cap=10_000,
        run_id="rs",
        **kw,
    )


def test_prompt_differs_only_for_s():
    assert system_prompt(None) == SYSTEM_PROMPT
    assert system_prompt("") == SYSTEM_PROMPT
    assert system_prompt(SCORECARD_PROMPT_LINE) == SYSTEM_PROMPT + "\n" + SCORECARD_PROMPT_LINE
    assert harness.CONDITIONS["A"].system_extra is None
    assert harness.CONDITIONS["B"].system_extra is None
    assert harness.CONDITIONS["S"].system_extra == SCORECARD_PROMPT_LINE
    assert harness.CONDITIONS["S"].cache and harness.CONDITIONS["S"].scorecard
    assert not harness.CONDITIONS["B"].scorecard


def test_meta_records_prompt_per_condition(tmp_path):
    d = _bench(tmp_path, ("A", "B", "S"))
    meta = json.loads((d / "meta.json").read_text())
    assert meta["prompts"]["A"] == meta["prompts"]["B"] == SYSTEM_PROMPT
    assert meta["prompts"]["S"] == SYSTEM_PROMPT + "\n" + SCORECARD_PROMPT_LINE
    assert meta["scorecard_shown"] == {"A": False, "B": False, "S": True}


class RecordingAgent:
    """Stand-in for a real agent: records its system_extra and whether the tool shows a card."""

    simulated = False
    seen: list = []

    def __init__(self):
        self.system_extra = None

    def solve(self, question, toolbox, task_id=None):
        out = toolbox.run_query("SELECT count(*) AS n FROM trips WHERE id < 5")
        RecordingAgent.seen.append((self.system_extra, "scorecard" in out))
        return AgentRun(1, True, 1, 0, 0, "submitted", 1)


def test_condition_s_wires_prompt_and_scorecard(tmp_path):
    RecordingAgent.seen = []
    d = _bench(tmp_path, ("B", "S"), agent_factory=lambda seed: RecordingAgent)
    meta = json.loads((d / "meta.json").read_text())
    assert meta["conditions"] == ["B", "S"]
    n = len(TASKS)
    assert RecordingAgent.seen[:n] == [(None, False)] * n  # B
    assert RecordingAgent.seen[n:] == [(SCORECARD_PROMPT_LINE, True)] * n  # S


def test_claude_agent_system_prompt_only_differs_for_s():
    sent = []

    class Client:
        def __init__(self):
            self.messages = self

        def create(self, **kw):
            sent.append(kw["system"])
            raise RuntimeError("stop")

    for extra in (None, SCORECARD_PROMPT_LINE):
        ClaudeAgent(Client(), model="claude-haiku-5-5", system_extra=extra).solve(
            "q", SimpleNamespace(queries=0, task_id=None)
        )
    assert sent == [SYSTEM_PROMPT, SYSTEM_PROMPT + "\n" + SCORECARD_PROMPT_LINE]


def test_scripted_run_reports_warning_rows_for_b_and_s(tmp_path):
    d = _bench(tmp_path, ("B", "S"))
    rep = harness.build_report(d, TASKS, check=stub_check)
    for c in ("B", "S"):
        m = rep["conditions"][c]["mean"]
        assert m["warnings_per_query"] is not None
        assert m["warned_query_pct"] is not None
    text = harness.format_report(rep)
    assert "warnings / query" in text and "queries with any warning %" in text
    assert "warned queries followed by a cleaner next query %" in text
    assert Verdict  # silence unused import


def _row(agent, n, outcome="executed"):
    sc = json.dumps({"warnings": ["w"] * n}) if n is not None else None
    return {"agent_id": agent, "outcome": outcome, "scorecard": sc}


def test_warning_metrics():
    log = [
        _row("a1", 2),
        _row("a1", 1),  # warned, next cleaner
        _row("a1", 1),  # warned, next not cleaner
        _row("a1", 1),
        _row("a2", 0),
        _row("a2", 1),  # clean then warned: not a pair
        _row("a2", 1, outcome="error"),  # ignored
        _row("a3", None),  # no scorecard: ignored
    ]
    m = harness.warning_metrics(log)
    assert m["warnings_per_query"] == 6 / 6
    assert m["warned_query_pct"] == 100.0 * 5 / 6
    # pairs with a warned first element: (2,1) yes, (1,1) no, (1,1) no, (1, none) n/a -> 1/3
    assert m["warned_then_cleaner_pct"] == 100.0 * 1 / 3
    empty = harness.warning_metrics([])
    assert empty == {
        "warnings_per_query": None,
        "warned_query_pct": None,
        "warned_then_cleaner_pct": None,
    }


def test_condition_d_enables_derivation_only_there():
    from ukaidb.bench.harness import CONDITIONS

    assert CONDITIONS["D"].derive and CONDITIONS["D"].cache
    assert not any(CONDITIONS[c].derive for c in ("A", "B", "S"))
