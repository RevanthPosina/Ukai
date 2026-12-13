"""--save-transcripts: per-attempt transcripts.jsonl in autopsy's generic JSONL import shape.
Offline: fake Claude client and fake Ollama transport."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace as NS

from ukaidb.agents.claude_agent import SYSTEM_PROMPT, ClaudeAgent
from ukaidb.agents.ollama_agent import OllamaAgent
from ukaidb.agents.scripted_agent import ScriptedAgent
from ukaidb.agents.tools import ToolBox
from ukaidb.backend.duckdb import DuckDBBackend
from ukaidb.bench import harness
from ukaidb.bench.__main__ import main
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine

TASKS = [
    {"id": "F1", "split": "dev", "question": "How many trips?", "answer": {"kind": "scalar"}},
    {"id": "F2", "split": "dev", "question": "Average fare?", "answer": {"kind": "scalar"}},
]


@dataclass
class Verdict:
    correct: bool
    reason: str = ""


def check_2000(task, submitted):
    return Verdict(submitted == 2000, f"want 2000 got {submitted!r}")


def engine_factory(state_dir: Path, cache_enabled: bool) -> AgentEngine:
    e = AgentEngine(DuckDBBackend(), state_dir=state_dir, cache_enabled=cache_enabled)
    e.load_table("trips", make_trips(2000, seed=3))
    return e


def tool_use(i, name, **inp):
    return NS(type="tool_use", id=f"tu{i}", name=name, input=inp)


def resp(*blocks, stop="tool_use"):
    return NS(content=list(blocks), stop_reason=stop, usage=NS(input_tokens=100, output_tokens=20))


class ScriptClient:
    """Answers 2000 on 'How many trips?' and 7 otherwise, after one query."""

    def __init__(self):
        self.n = 0
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.n += 1
        q = kw["messages"][0]["content"]
        if self.n == 1:
            return resp(
                NS(type="text", text="Counting."),
                tool_use(1, "run_query", sql="SELECT count(*) AS n FROM trips"),
            )
        return resp(tool_use(2, "submit_answer", answer=2000 if "many" in q else 7))


def run(tmp_path, agent_factory, **kw):
    return harness.run_benchmark(
        TASKS,
        agent_kind="claude",
        model="claude-haiku-5-5",
        conditions=["B"],
        seeds=1,
        workers=2,
        out_dir=tmp_path,
        engine_factory=engine_factory,
        agent_factory=agent_factory,
        run_id="t",
        **kw,
    )


def claude_factory(seed):
    return lambda: ClaudeAgent(ScriptClient(), model="claude-haiku-5-5")


def read_rows(run_dir: Path) -> list[dict]:
    return [json.loads(x) for x in (run_dir / "B" / "seed0" / "transcripts.jsonl").open()]


def assert_autopsy_shape(row: dict) -> None:
    """The fields autopsy's parse_generic_jsonl reads, with the types it expects."""
    assert isinstance(row["id"], str) and isinstance(row["task_id"], str)
    assert row["passed"] in (True, False, None)
    assert row["outcome"] in ("pass", "fail", "")
    for k in ("tokens_in", "tokens_out", "duration_ms"):
        assert isinstance(row[k], int)
    assert isinstance(row["metadata"], dict)
    for m in row["messages"]:
        assert m["role"] in ("system", "user", "assistant", "tool")
        for tc in m.get("tool_calls", []):
            assert isinstance(tc["id"], str) and isinstance(tc["function"]["name"], str)
        if m["role"] == "tool":
            assert isinstance(m["name"], str) and isinstance(m["content"], str)


def test_claude_transcripts_written_and_graded(tmp_path):
    run_dir = run(tmp_path, claude_factory, save_transcripts=True, check=check_2000)
    rows = {r["task_id"]: r for r in read_rows(run_dir)}
    assert set(rows) == {"F1", "F2"}
    for r in rows.values():
        assert_autopsy_shape(r)
    f1, f2 = rows["F1"], rows["F2"]
    assert f1["passed"] is True and f1["outcome"] == "pass"
    assert f2["passed"] is False and f2["outcome"] == "fail" and "got 7" in f2["grader_evidence"]
    assert f1["id"] == "B-s0-F1" and f1["agent"] == "ukaidb-bench:B"
    assert f1["model"] == "claude-haiku-5-5" and f1["cost_usd"] > 0
    assert f1["tokens_in"] == 200 and f1["tokens_out"] == 40
    assert f1["metadata"]["condition"] == "B" and f1["metadata"]["answer"] == 2000
    roles = [m["role"] for m in f1["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "assistant", "tool"]
    sys_msg, user, a1, t1 = f1["messages"][:4]
    assert sys_msg["content"] == SYSTEM_PROMPT and user["content"] == "How many trips?"
    assert a1["content"] == "Counting."
    call = a1["tool_calls"][0]
    assert call["id"] == "tu1" and call["function"]["name"] == "run_query"
    assert json.loads(call["function"]["arguments"]) == {"sql": "SELECT count(*) AS n FROM trips"}
    assert t1["name"] == "run_query" and t1["tool_call_id"] == "tu1" and "2000" in t1["content"]
    assert t1["is_error"] is False
    assert json.loads((run_dir / "meta.json").read_text())["transcripts"] is True


def test_off_by_default(tmp_path):
    run_dir = run(tmp_path, claude_factory, check=check_2000)
    assert not (run_dir / "B" / "seed0" / "transcripts.jsonl").exists()
    assert json.loads((run_dir / "meta.json").read_text())["transcripts"] is False


def test_checker_error_gives_unknown_outcome(tmp_path):
    def broken(task, submitted):
        raise KeyError(task["id"])

    rows = read_rows(run(tmp_path, claude_factory, save_transcripts=True, check=broken))
    assert all(r["passed"] is None and r["outcome"] == "" for r in rows)
    assert all("checker error: KeyError" in r["grader_evidence"] for r in rows)


def test_ollama_transcript_names_tools(tmp_path):
    e = engine_factory(tmp_path / "st", True)
    tb = ToolBox(e, e.session("a"), row_cap=5)
    replies = iter(
        [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "function": {"name": "submit_answer", "arguments": {"answer": 1}},
                        }
                    ],
                },
                "prompt_eval_count": 10,
                "eval_count": 2,
            }
        ]
    )
    r = OllamaAgent(model="m", host="http://h:1", transport=lambda u, p: next(replies)).solve(
        "q", tb, "F1"
    )
    e.close()
    assert [m["role"] for m in r.transcript] == ["system", "user", "assistant", "tool"]
    tool = r.transcript[-1]
    assert tool["name"] == "submit_answer" and "tool_name" not in tool
    assert_autopsy_shape(
        {
            **harness.transcript_row(
                harness.TaskRecord("F1", 0, "B", "x", 1, True, "submitted", 1, 10, 2, 0, None, 0.1),
                TASKS[0],
                r,
                check_2000,
            )
        }
    )


def test_scripted_rows_have_no_messages_and_cli_has_flag(tmp_path, capsys):
    tasks = [{**t, "reference_sql": "SELECT count(*) FROM trips", "dataset": "taxi"} for t in TASKS]
    out = tmp_path / "runs"
    harness.run_benchmark(
        tasks,
        agent_kind="scripted",
        model=None,
        conditions=["B"],
        seeds=1,
        workers=1,
        out_dir=out,
        engine_factory=engine_factory,
        agent_factory=lambda seed: lambda: ScriptedAgent(seed),
        row_cap=10_000,
        run_id="s",
        save_transcripts=True,
        check=check_2000,
    )
    rows = [json.loads(x) for x in (out / "s" / "B" / "seed0" / "transcripts.jsonl").open()]
    assert len(rows) == 2 and all(r["messages"] == [] and r["model"] == "scripted" for r in rows)
    assert all(r["metadata"]["simulated"] is True for r in rows)
    assert "--save-transcripts" in _run_help(capsys)


def _run_help(capsys) -> str:
    try:
        main(["run", "--help"])
    except SystemExit:
        pass
    return capsys.readouterr().out
