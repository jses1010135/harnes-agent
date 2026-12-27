"""What the built-in graphs share: rounds of an answer (react's nodes) and a check of it.

    agent ⇄ tools → check → agent … until the check passes or max_rounds is reached

All rounds are one conversation: a check that is not passed adds what is to be better as a user
message. The answer is in `final` while it is checked, and stays there as the result if it was
the last one, passed or not.

What the user says joins the conversation, wherever the run is, and an answer given before is
not checked any more: the next one is, against all the user has said.
"""

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from typing import Annotated

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from agentloop.loop.deps import LoopDeps
from agentloop.loop.react import add_react
from agentloop.loop.state import AgentState, further_input

Criterion = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class RoundsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_rounds: int = Field(3, strict=True, ge=1, le=10, description="最多幾輪")


@dataclass
class Verdict:
    passed: bool
    evaluation: dict  # the event's data, without the round
    feedback: str  # for the next round


class RoundsState(AgentState):
    """round: how many answers have been checked."""

    over: bool  # whether the last check ended the run


def further_rounds_input(
    values: dict, texts: list[str], unknown: Collection[str] = ()
) -> dict:
    """further_input for these graphs. If the rounds were over, what the user asks for now gets
    rounds of its own."""
    added = further_input(values, texts, unknown)
    return {**added, "round": 0, "over": False} if values.get("over") else added


def work_to_check(state: dict) -> str:
    """For a check's prompt: what the user asked for, and the latest answer."""
    said = "\n\n".join(state["said"])
    return f"使用者的要求：\n{said}\n\n要檢查的回答：\n<answer>\n{state['final']}\n</answer>"


def build_rounds(
    deps: LoopDeps, max_rounds: int, name: str, check: Callable[[dict], Awaitable[Verdict]]
) -> StateGraph:
    """name: the check's node. check is given the state, and emits nothing."""
    async def checking(state: RoundsState) -> dict:
        verdict = await check(state)
        round = state["round"] + 1
        await deps.emit("evaluation", {**verdict.evaluation, "round": round})
        await deps.emit("progress", {"mode": "activity", "label": f"檢查第 {round} 輪的回答"})
        if verdict.passed or round >= max_rounds:
            return {"round": round, "over": True}
        text = f"這個回答沒有通過檢查。請依下面的意見修改，再給出完整的回答：\n{verdict.feedback}"
        return {"round": round, "final": None, "messages": [{"role": "user", "content": text}]}

    def after_check(state: RoundsState) -> str:
        return "agent" if state["final"] is None else END

    graph = StateGraph(RoundsState)
    add_react(graph, deps, then=name)
    graph.add_node(name, checking)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges(name, after_check, ["agent", END])
    return graph
