"""Ollama agent: a manual tool loop over POST /api/chat (REAL local LLM calls, free).

Same system prompt, tools, toolbox, row cap and max_turns as ClaudeAgent so results are
comparable. Stdlib only (urllib). `transport` is injectable so tests run fully offline.
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable
from typing import Any

from ukaidb.agents.base import AgentRun
from ukaidb.agents.claude_agent import SYSTEM_PROMPT, system_prompt  # noqa: F401
from ukaidb.agents.tools import TOOLS, ToolBox, render_tool_result

DEFAULT_HOST = "http://localhost:11434"
NUDGE = "Call submit_answer with your final answer now."

Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


def default_model() -> str:
    return os.environ.get("UKAI_OLLAMA_MODEL", "gemma4")


def default_host() -> str:
    return os.environ.get("OLLAMA_HOST", DEFAULT_HOST)


def normalize_host(host: str) -> str:
    host = host.strip().rstrip("/")
    return host if "://" in host else f"http://{host}"


def ollama_tools(tools: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """tools.TOOLS (or the given tool defs) in Ollama's function-tool format."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["input_schema"],
            },
        }
        for t in (TOOLS if tools is None else tools)
    ]


def http_post(url: str, payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read())


def http_get(url: str, timeout_s: float = 5.0) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=timeout_s) as resp:
        return json.loads(resp.read())


def list_models(host: str, timeout_s: float = 5.0) -> list[str]:
    """Names of installed models (raises OSError/ValueError if the server is unreachable)."""
    data = http_get(f"{normalize_host(host)}/api/tags", timeout_s)
    return [m.get("name", "") for m in data.get("models", [])]


def model_installed(model: str, installed: list[str]) -> bool:
    """`gemma4` matches `gemma4:latest`; an explicit tag must match exactly."""
    if model in installed:
        return True
    return ":" not in model and f"{model}:latest" in installed


def parse_arguments(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Tool-call arguments arrive as a dict or a JSON string. Returns (args, error)."""
    if isinstance(raw, dict):
        return raw, None
    if raw is None or raw == "":
        return {}, None
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
        except json.JSONDecodeError as e:
            return None, f"arguments are not valid JSON: {e.msg}"
        if isinstance(val, dict):
            return val, None
        return None, "arguments must be a JSON object"
    return None, "arguments must be a JSON object"


class OllamaAgent:
    def __init__(
        self,
        model: str | None = None,
        host: str | None = None,
        max_turns: int = 15,
        num_ctx: int = 8192,
        timeout_s: float = 300,
        transport: Transport | None = None,
        system_extra: str | None = None,
    ) -> None:
        self.system_extra = system_extra
        self.model = model or default_model()
        self.host = normalize_host(host or default_host())
        self.max_turns = max_turns
        self.num_ctx = num_ctx
        self.timeout_s = timeout_s
        self.transport: Transport = transport or (lambda url, p: http_post(url, p, timeout_s))

    def solve(self, task_question: str, toolbox: ToolBox, task_id: str | None = None) -> AgentRun:
        toolbox.task_id = task_id
        run = AgentRun(None, False, 0, 0, 0, "max_turns", 0, model=f"ollama:{self.model}")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt(self.system_extra)},
            {"role": "user", "content": task_question},
        ]
        q0 = toolbox.queries
        nudged = False
        url = f"{self.host}/api/chat"
        tools = ollama_tools(toolbox.tool_defs())
        try:
            for _ in range(self.max_turns):
                payload = {
                    "model": self.model,
                    "stream": False,
                    "messages": messages,
                    "tools": tools,
                    "options": {"num_ctx": self.num_ctx, "temperature": 0},
                }
                resp = self.transport(url, payload)
                run.turns += 1
                run.input_tokens += int(resp.get("prompt_eval_count") or 0)
                run.output_tokens += int(resp.get("eval_count") or 0)
                msg = resp.get("message") or {}
                calls = msg.get("tool_calls") or []
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.get("content") or "",
                        **({"tool_calls": calls} if calls else {}),
                    }
                )
                if not calls:
                    if nudged:
                        run.stop = "no_submit"
                        break
                    nudged = True
                    messages.append({"role": "user", "content": NUDGE})
                    continue
                for call in calls:
                    messages.append(self._handle(call, toolbox, run))
                if run.submitted:
                    run.stop = "submitted"
                    break
        except Exception as e:  # connection/HTTP errors end this run, not the benchmark
            run.stop, run.error = "error", f"{type(e).__name__}: {e}"
        run.queries = toolbox.queries - q0
        run.transcript = [_transcript_entry(m) for m in messages]
        return run

    @staticmethod
    def _handle(call: dict[str, Any], toolbox: ToolBox, run: AgentRun) -> dict[str, Any]:
        fn = call.get("function") or {}
        name = str(fn.get("name") or "")
        args, err = parse_arguments(fn.get("arguments"))
        if args is None:
            text = render_tool_result({"status": "error", "error": err})
        elif name == "submit_answer":
            if run.submitted or "answer" not in args:
                text = render_tool_result(
                    {"status": "error", "error": "already submitted or missing answer"}
                )
            else:
                run.answer, run.submitted = args["answer"], True
                text = render_tool_result({"status": "ok", "recorded": True})
        else:
            text, _ = toolbox.execute_tool(name, args)
        return {"role": "tool", "tool_name": name, "content": text}


def _transcript_entry(m: dict[str, Any]) -> dict[str, Any]:
    """Ollama messages are already OpenAI-style; tool messages carry `tool_name`."""
    out = {k: v for k, v in m.items() if k != "tool_name"}
    if "tool_name" in m:
        out["name"] = m["tool_name"]
    return out
