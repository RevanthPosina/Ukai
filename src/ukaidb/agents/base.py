"""Shared agent result type."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Stop = Literal["submitted", "max_turns", "error", "budget", "no_submit"]


@dataclass
class AgentRun:
    answer: Any  # scalar or list of row-lists; None if nothing was submitted
    submitted: bool
    turns: int
    input_tokens: int
    output_tokens: int
    stop: Stop
    queries: int  # run_query calls made
    error: str | None = None
    simulated: bool = False  # True for ScriptedAgent: no LLM was involved
    model: str | None = None  # model id for real agents
    # JSON-safe message list (role system/user/assistant/tool, OpenAI-style tool_calls);
    # empty for agents with no LLM. Written only when the bench runs with --save-transcripts.
    transcript: list[dict[str, Any]] = field(default_factory=list)
