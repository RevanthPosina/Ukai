"""OllamaAgent against a fake transport. Fully offline."""

from __future__ import annotations

import json

import pytest

from ukaidb.agents import ollama_agent
from ukaidb.agents.claude_agent import SYSTEM_PROMPT
from ukaidb.agents.ollama_agent import NUDGE, OllamaAgent, ollama_tools
from ukaidb.agents.tools import TOOLS, UNTRUSTED_PREFIX, ToolBox
from ukaidb.bench.synthetic import make_trips
from ukaidb.engine.api import AgentEngine


def call(name, args, i=0):
    return {"id": f"c{i}", "function": {"index": 0, "name": name, "arguments": args}}


def reply(*calls, content="", pin=100, pout=20):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = list(calls)
    return {"message": msg, "prompt_eval_count": pin, "eval_count": pout}


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, payload):
        self.calls.append((url, json.loads(json.dumps(payload))))  # snapshot
        if not self.responses:
            raise AssertionError("FakeTransport out of responses")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class Forever(FakeTransport):
    def __init__(self, make):
        super().__init__([])
        self.make = make

    def __call__(self, url, payload):
        self.calls.append((url, payload))
        return self.make(len(self.calls))


@pytest.fixture
def box(tmp_path):
    e = AgentEngine(state_dir=tmp_path / "st")
    e.load_table("trips", make_trips(300, seed=1))
    s = e.session("agent-x")
    yield ToolBox(e, s, row_cap=5)
    e.close()


def agent(t, **kw):
    return OllamaAgent(model="m", host="http://h:1", transport=t, **kw)


def test_flow_tool_call_query_submit(box):
    t = FakeTransport(
        [
            reply(call("get_schema", {})),
            reply(call("run_query", {"sql": "SELECT count(*) AS n FROM trips"}, 1), pin=200),
            reply(call("submit_answer", {"answer": 300}, 2), pin=300, pout=5),
        ]
    )
    r = agent(t).solve("How many trips?", box, "t1")
    assert r.submitted and r.answer == 300 and r.stop == "submitted"
    assert r.turns == 3 and r.queries == 1
    assert r.model == "ollama:m" and r.simulated is False
    url, p0 = t.calls[0]
    assert url == "http://h:1/api/chat"
    assert p0["model"] == "m" and p0["stream"] is False
    assert p0["options"] == {"num_ctx": 8192, "temperature": 0}
    assert p0["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    assert p0["messages"][1] == {"role": "user", "content": "How many trips?"}
    # follow-up carries the assistant message with its tool_calls, then tool results
    msgs = t.calls[1][1]["messages"]
    assert msgs[2]["role"] == "assistant" and msgs[2]["tool_calls"][0]["function"]["name"] == (
        "get_schema"
    )
    assert msgs[3]["role"] == "tool" and msgs[3]["tool_name"] == "get_schema"
    assert msgs[3]["content"].startswith(UNTRUSTED_PREFIX)
    last = t.calls[2][1]["messages"][-1]
    assert last["tool_name"] == "run_query" and '"row_count": 1' in last["content"]


def test_usage_accounting_and_cost(box):
    t = FakeTransport(
        [
            reply(call("get_schema", {}), pin=111, pout=7),
            reply(call("submit_answer", {"answer": 1}), pin=222, pout=9),
        ]
    )
    r = agent(t).solve("q", box, "t")
    assert (r.input_tokens, r.output_tokens) == (333, 16)


def test_arguments_as_json_string(box):
    t = FakeTransport(
        [
            reply(call("run_query", '{"sql": "SELECT count(*) AS n FROM trips"}')),
            reply(call("submit_answer", '{"answer": [[300]]}', 1)),
        ]
    )
    r = agent(t).solve("q", box, "t")
    assert r.submitted and r.answer == [[300]] and r.queries == 1
    assert '"status": "ok"' in t.calls[1][1]["messages"][-1]["content"]


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", 7])
def test_malformed_arguments_become_tool_error(box, bad):
    t = FakeTransport([reply(call("run_query", bad)), reply(call("submit_answer", {"answer": 1}))])
    r = agent(t).solve("q", box, "t")
    assert r.submitted and r.queries == 0
    tool_msg = t.calls[1][1]["messages"][-1]
    assert tool_msg["role"] == "tool" and '"status": "error"' in tool_msg["content"]


def test_missing_sql_and_unknown_tool_are_errors(box):
    t = FakeTransport(
        [
            reply(call("run_query", {}), call("nope", {}, 1)),
            reply(call("submit_answer", {"answer": 1}, 2)),
        ]
    )
    r = agent(t).solve("q", box, "t")
    assert r.submitted
    tool_msgs = t.calls[1][1]["messages"][-2:]
    assert all('"status": "error"' in m["content"] for m in tool_msgs)


def test_submit_missing_answer_is_error_not_submission(box):
    t = FakeTransport(
        [reply(call("submit_answer", {})), reply(call("submit_answer", {"answer": 2}))]
    )
    r = agent(t).solve("q", box, "t")
    assert r.submitted and r.answer == 2 and r.turns == 2


def test_no_tool_call_nudges_once_then_no_submit(box):
    t = FakeTransport([reply(content="I think it is 300."), reply(content="Done.")])
    r = agent(t).solve("q", box, "t")
    assert r.stop == "no_submit" and not r.submitted and r.turns == 2
    assert len(t.calls) == 2
    nudge = t.calls[1][1]["messages"][-1]
    assert nudge == {"role": "user", "content": NUDGE}
    assert NUDGE == "Call submit_answer with your final answer now."


def test_nudge_can_recover(box):
    t = FakeTransport([reply(content="hmm"), reply(call("submit_answer", {"answer": 5}))])
    r = agent(t).solve("q", box, "t")
    assert r.submitted and r.answer == 5 and r.stop == "submitted"


def test_max_turns(box):
    t = Forever(lambda i: reply(call("get_schema", {}, i)))
    r = agent(t, max_turns=4).solve("q", box, "t")
    assert r.stop == "max_turns" and r.turns == 4 and not r.submitted
    assert len(t.calls) == 4


def test_connection_error_is_stop_error(box):
    t = FakeTransport([ConnectionRefusedError("refused")])
    r = agent(t).solve("q", box, "t")
    assert r.stop == "error" and "refused" in r.error and not r.submitted


def test_tools_match_tools_constant():
    conv = ollama_tools()
    assert len(conv) == len(TOOLS) == 3
    for c, t in zip(conv, TOOLS, strict=True):
        assert c["type"] == "function"
        assert c["function"] == {
            "name": t["name"],
            "description": t["description"],
            "parameters": t["input_schema"],
        }


def test_system_prompt_is_claudes():
    assert ollama_agent.SYSTEM_PROMPT is SYSTEM_PROMPT


def test_model_installed_matching():
    inst = ["gemma4:latest", "llama3.2:latest", "foo:7b"]
    assert ollama_agent.model_installed("gemma4", inst)
    assert ollama_agent.model_installed("foo:7b", inst)
    assert not ollama_agent.model_installed("foo", inst)
    assert not ollama_agent.model_installed("gemma3", inst)


def test_defaults_from_env(monkeypatch):
    monkeypatch.setenv("UKAI_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("OLLAMA_HOST", "10.0.0.5:11434")
    a = OllamaAgent(transport=lambda u, p: {})
    assert a.model == "llama3.2" and a.host == "http://10.0.0.5:11434"
