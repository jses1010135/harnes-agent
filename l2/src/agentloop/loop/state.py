"""The state every loop graph shares."""

from typing import Annotated, TypedDict


def append_only(old: list | None, new: list) -> list:
    """The history only grows: a node returns the messages to add, never a rewrite (D3)."""
    if not isinstance(new, list):
        raise TypeError(f"messages are added as a list, not {type(new).__name__}")
    return [*(old or []), *new]


class AgentState(TypedDict):
    messages: Annotated[list[dict], append_only]  # Anthropic messages, as sent
    plan: list[str] | None
    final: str | None  # the answer, once there is one
    decisions: dict[str, dict]  # approval answers by tool_use id
    round: int
