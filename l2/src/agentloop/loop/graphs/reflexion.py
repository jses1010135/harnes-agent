"""graph:reflexion: answer, check against a success criterion, answer again with the critique."""

from langgraph.graph import StateGraph
from pydantic import Field

from agentloop.loop.deps import LoopDeps
from agentloop.loop.graphs.registry import register_graph
from agentloop.loop.graphs.rounds import (
    Criterion, RoundsArgs, Verdict, build_rounds, further_rounds_input, work_to_check)
from agentloop.loop.structured import structured

CHECK_SCHEMA = {
    "type": "object",
    "properties": {
        "passed": {"type": "boolean", "description": "回答是否完全符合成功條件"},
        "critique": {"type": "string", "description": "沒有符合的地方，以及要怎麼改"},
    },
    "required": ["passed", "critique"],
    "additionalProperties": False,
}


class ReflexionArgs(RoundsArgs):
    success_criteria: Criterion = Field(description="回答要符合的成功條件")


def build_reflexion(deps: LoopDeps, args: ReflexionArgs) -> StateGraph:
    async def check(state: dict) -> Verdict:
        prompt = (
            f"{work_to_check(state)}\n\n成功條件：\n{args.success_criteria}\n\n"
            "判斷這個回答是否符合成功條件，也符合使用者的要求。只做判斷，不要重寫回答。"
            "沒有符合時，在 critique 具體寫出哪裡不符合、要怎麼改。")
        answer = await structured(deps, prompt, CHECK_SCHEMA, dict)
        return Verdict(answer["passed"], {"criteria": args.success_criteria, **answer},
                       answer["critique"])

    return build_rounds(deps, args.max_rounds, "check", check)


register_graph(
    "graph:reflexion", build_reflexion, ReflexionArgs,
    "回答後依成功條件檢查，沒有通過就依意見修改，直到通過或達到輪數上限",
    further=further_rounds_input)
