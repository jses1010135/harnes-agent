"""What a loop graph is given to work with; the RunManager provides it."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from agentloop.llm.client import LLMClient
from agentloop.mcp.tool_gateway import ToolGateway
from agentloop.runs.approvals import Approvals

Emit = Callable[[str, dict], Awaitable[None]]  # (event type, data)


async def _nobody(calls_made: bool) -> None:
    """For a graph by itself: nothing is stored."""


@dataclass
class LoopDeps:
    llm: LLMClient
    tools: ToolGateway
    emit: Emit  # the run's event outlet: transient fragments go out at once, the rest
    # are stored with the step they belong to
    system: str
    limits_check: Callable[[], Awaitable[str | None]]  # a pause_reason, or None
    approvals: Approvals = field(default_factory=Approvals)  # the run's; none are given here
    # (task, loop) -> a sub-agent's answer, or SubagentError. None where none may be started.
    spawn: Callable[[str, str], Awaitable[str]] | None = None
    # Before a tool is called: stores and publishes what was emitted so far, tool.started last.
    # calls_made: whether the node has made a call already. If this raises, make no other.
    announce: Callable[[bool], Awaitable[None]] = _nobody
    # The tool definitions of the thread, sent with each of its requests (react.definitions).
    definitions: list[dict] = field(default_factory=list)
    for_subagent: bool = False  # whether this run is one: it can ask for no approval
