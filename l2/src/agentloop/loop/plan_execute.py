"""The plan-and-execute loop: planner → a step (react's nodes) → replan → the next step …

Each step is a conversation segment of its own (loop/state.py). planner and replan leave the
text that opens the next one in `opening`, and it enters the history with the step's first
turn, so a plan can still be changed until then.

What the user says during a step joins its conversation, and replan is told as well. At any
other point there is no conversation to join: the plan is made anew with it.
"""

import operator
from collections.abc import Collection
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from agentloop.loop.deps import LoopDeps
from agentloop.loop.react import add_react
from agentloop.loop.state import AgentState, further_input
from agentloop.loop.structured import structured

MAX_STEPS = 10  # of a plan, and of what a replan leaves to do
_SHORT = 500  # characters of an earlier step's result in a step's opening
_LONG = 4_000  # and in what replan is given

_STEPS = {"type": "array", "items": {"type": "string"}}
PLAN_SCHEMA = {
    "type": "object",
    "properties": {"steps": {**_STEPS, "description": f"依序執行的步驟，1 到 {MAX_STEPS} 個"}},
    "required": ["steps"],
    "additionalProperties": False,
}
REPLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean", "description": "使用者的要求是否已經全部完成"},
        "plan": {**_STEPS, "description": (
            f"done 為 false 且剩下的步驟需要改變時，新的剩下的步驟，最多 {MAX_STEPS} 個；"
            "不需要改變時省略")},
        "answer": {"type": "string", "description": "done 為 true 時，給使用者的完整回答"},
    },
    "required": ["done"],
    "additionalProperties": False,
}


class Completed(TypedDict):
    step: str
    result: str


class PlanState(AgentState):
    """plan holds the steps not completed; the first is the one under way. final is the
    answer of the step just ended until replan has taken it, and then the run's."""

    completed: Annotated[list[Completed], operator.add]
    heard: int  # how many of `said` the plan was made with
    waiting: list[str]  # what the user said outside a step, not in a plan or a step yet


def _in_step(state: dict) -> bool:
    """Whether a step's conversation has begun and not ended."""
    return bool(state.get("plan")) and state.get("opening") is None and state.get("final") is None


def _entry(state: PlanState) -> str:
    """Where the graph goes on after its input: the prompt, or what the user says next."""
    if _in_step(state):
        return "agent"
    # A step that has ended is not recorded before replan has run.
    if state["completed"] or state["final"] is not None:
        return "replan"
    return "planner"


def further_plan_input(values: dict, texts: list[str], unknown: Collection[str] = ()) -> dict:
    """further_input for this loop. Outside a step the texts are only noted: _entry leads to
    the node that plans with them, and final still is the result it has to take."""
    if _in_step(values):
        return further_input(values, texts, unknown)
    return {"said": texts, "waiting": [*(values.get("waiting") or []), *texts]}


def _steps(given: list[str]) -> list[str]:
    steps = [step.strip() for step in given if step.strip()]
    if len(steps) > MAX_STEPS:
        raise ValueError(f"a plan of {len(steps)} steps; at most {MAX_STEPS}")
    return steps


def _parse_plan(answer: dict) -> list[str]:
    steps = _steps(answer["steps"])
    if not steps:
        raise ValueError("a plan without steps")
    return steps


def _parse_replan(answer: dict) -> tuple[bool, list[str] | None, str | None]:
    """(done, the new plan if one is given, the answer if there is one)"""
    if answer["done"]:
        return True, None, (answer.get("answer") or "").strip() or None
    return False, None if "plan" not in answer else _steps(answer["plan"]), None


def _cut(text: str, length: int) -> str:
    return text if len(text) <= length else text[:length] + "…（已截斷）"


def _request(said: list[str]) -> str:
    return "使用者的要求：\n" + "\n\n".join(said)


def _done_so_far(completed: list[Completed], length: int) -> str:
    return "已完成的步驟與結果：\n" + "\n".join(
        f"{i}. {c['step']}\n結果：{_cut(c['result'], length)}"
        for i, c in enumerate(completed, 1))


def _opening(said: list[str], completed: list[Completed], step: str) -> str:
    """The first message of a step's conversation."""
    parts = [_request(said)]
    if completed:
        parts.append(_done_so_far(completed, _SHORT))
    parts.append(f"這項工作分成幾個步驟進行。現在只做這一步：\n{step}")
    return "\n\n".join(parts)


def build_plan_execute(deps: LoopDeps) -> StateGraph:
    async def progress(completed: int, plan: list[str], label: str) -> None:
        await deps.emit("progress", {"mode": "plan", "current": completed,
                                     "total": completed + len(plan), "label": label})

    async def planner(state: PlanState) -> dict:
        said = state["said"]
        plan = await structured(
            deps, f"{_request(said)}\n\n把這項工作分成依序執行的步驟，1 到 {MAX_STEPS} 個。"
            "每一步都要具體，並能單獨執行。只列出步驟，不要執行。",
            PLAN_SCHEMA, _parse_plan)
        if plan != state["plan"]:
            await deps.emit("plan.updated", {"plan": plan, "completed": 0})
        await progress(0, plan, plan[0])
        return {"plan": plan, "heard": len(said), "waiting": [], "final": None,
                "opening": _opening(said, [], plan[0])}

    async def replan(state: PlanState) -> dict:
        said, heard, remaining = state["said"], state["heard"], state["plan"]
        ended: list[Completed] = []
        if remaining and state["final"] is not None:
            ended = [{"step": remaining[0], "result": state["final"]}]
            remaining = remaining[1:]
        completed = state["completed"] + ended

        parts = [_request(said[:heard]), _done_so_far(completed, _LONG),
                 "剩下的步驟：\n" + ("\n".join(remaining) or "（沒有）")]
        if said[heard:]:
            parts.append("使用者後來補充的指示，計畫要依此調整：\n" + "\n\n".join(said[heard:]))
        parts.append(
            "判斷使用者的要求是否已經全部完成。完成時 done 為 true，並在 answer 寫出給使用者的"
            "完整回答。還沒完成時 done 為 false；剩下的步驟需要改變，或已經沒有步驟時，"
            f"在 plan 列出新的剩下的步驟（最多 {MAX_STEPS} 個，不含已完成的）。")
        done, new, answer = await structured(
            deps, "\n\n".join(parts), REPLAN_SCHEMA, _parse_replan)

        plan = remaining if new is None else new
        if not done and not plan and state.get("waiting"):
            # Not done, and no agent has seen what the user said: that is what is left to do.
            plan = ["\n\n".join(state["waiting"])]
        update = {"completed": ended, "heard": len(said), "waiting": []}
        if done or not plan:
            await progress(len(completed), [], "完成")
            return {**update, "plan": [], "opening": None,
                    "final": completed[-1]["result"] if answer is None else answer}
        if plan != remaining:
            await deps.emit("plan.updated", {
                "plan": [*(c["step"] for c in completed), *plan], "completed": len(completed)})
        await progress(len(completed), plan, plan[0])
        return {**update, "plan": plan, "final": None,
                "opening": _opening(said, completed, plan[0])}

    def after_replan(state: PlanState) -> str:
        return "agent" if state["plan"] else END

    graph = StateGraph(PlanState)
    graph.add_node("planner", planner)
    graph.add_node("replan", replan)
    add_react(graph, deps, then="replan", activity=False)
    graph.add_conditional_edges(START, _entry, ["planner", "agent", "replan"])
    graph.add_edge("planner", "agent")
    graph.add_conditional_edges("replan", after_replan, ["agent", END])
    return graph
