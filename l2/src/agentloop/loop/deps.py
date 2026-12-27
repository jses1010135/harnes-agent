"""What a loop graph is given to work with; the RunManager provides it."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from agentloop.llm.client import LLMClient
from agentloop.mcp.tool_gateway import ToolGateway

Emit = Callable[[str, dict], Awaitable[None]]  # (event type, data)


@dataclass
class LoopDeps:
    llm: LLMClient
    tools: ToolGateway
    emit: Emit  # the run's event outlet: transient fragments go out at once, the rest
    # are stored with the step they belong to
    system: str
    limits_check: Callable[[], Awaitable[str | None]]  # a pause_reason, or None
    spawn: Callable | None = None  # spawn_subagent (Task 10)
    for_subagent: bool = False
