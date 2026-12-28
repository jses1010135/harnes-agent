"""The vocabulary of L2's REST and SSE interface (spec 3.1)."""

from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

RunStatus = Literal[
    "queued", "running", "awaiting_approval", "pausing", "paused", "completed", "failed", "aborted"
]
PauseReason = Literal[
    "user_stop",
    "limit_steps",
    "limit_tokens",
    "limit_time",
    "server_restart",
    "edit_pending",
    "llm_error",
    "state_unavailable",
]
# A paused run is still active: it has to be resumed or aborted before another one starts.
ACTIVE_STATUSES = frozenset({"queued", "running", "awaiting_approval", "pausing", "paused"})

# The 17 rows of the spec's event table; the tool.* and subagent.* rows name several types.
EVENT_TYPES = frozenset({
    "run.status",
    "loop.selected",
    "progress",
    "plan.updated",
    "llm.token",
    "llm.thinking",
    "session.updated",
    "tool.started",
    "tool.finished",
    "tool.error",
    "approval.requested",
    "approval.resolved",
    "subagent.spawned",
    "subagent.finished",
    "usage.updated",
    "limit.reached",
    "context.compacted",
    "evaluation",
    "memory.error",
    "run.result",
})


def now() -> str:
    """The time as every timestamp of L2 has it: UTC, to the millisecond."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Event(TypedDict):
    seq: int | None  # None for a transient event, which is never stored
    run_id: str | None  # None for session.updated of a session without runs
    type: str
    ts: str
    data: dict[str, Any]


def TRANSIENT(ev: Event) -> bool:
    """A streamed fragment: pushed to live subscribers only, without a seq (D8)."""
    return ev["type"] in ("llm.token", "llm.thinking") and not ev["data"].get("final")


def shown(run: dict) -> dict:
    """A run's record as the API gives it: without its system prompt, which is long and holds
    what L3 remembers, and without its tool definitions, which are the MCP servers' own."""
    return {key: value for key, value in run.items() if key not in ("system_prompt", "tools")}


class ApiError(Exception):
    """A request L2 refuses: the HTTP status and why."""

    def __init__(self, status: int, detail: Any):
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class _Request(BaseModel):
    """A request body: a mistyped key is an error, not a silently ignored one."""

    model_config = ConfigDict(extra="forbid")


class LimitsIn(_Request):
    steps: int | None = Field(None, gt=0)
    tokens: int | None = Field(None, gt=0)
    time_seconds: int | None = Field(None, gt=0)


class CreateRun(_Request):
    prompt: str = Field(min_length=1)
    loop: str | None = None
    limits: LimitsIn | None = None
    graph_args: dict[str, Any] | None = None


class ResumeIn(_Request):
    edit_prompt: str | None = Field(None, min_length=1)
    loop: str | None = None
    limits: LimitsIn | None = None


class EditIn(_Request):
    prompt: str = Field(min_length=1)


class ApprovalIn(_Request):
    decision: Literal["approve", "reject"]
    reason: str | None = None


class PatchSession(_Request):
    title: str = Field(min_length=1, max_length=100)
