"""graph:evaluator_optimizer: answer, score against a rubric, improve until the total is enough."""

from typing import Annotated

from langgraph.graph import StateGraph
from pydantic import Field

from agentloop.loop.deps import LoopDeps
from agentloop.loop.graphs.registry import register_graph
from agentloop.loop.graphs.rounds import (
    NonBlank, RoundsArgs, Verdict, build_rounds, further_rounds_input, work_to_check)
from agentloop.loop.structured import structured

MAX_SCORE = 10


class EvaluatorOptimizerArgs(RoundsArgs):
    rubric: Annotated[list[NonBlank], Field(min_length=1, max_length=20)] = Field(
        description="評分標準，每一項各得一個分數")
    threshold: float = Field(
        8.0, ge=0, le=MAX_SCORE, allow_inf_nan=False, description="總分達到多少就通過，0 到 10")


def evaluation_schema(rubric: list[str]) -> dict:
    """The API takes no minimum or maximum in a schema: _in_range checks the scores."""
    criteria = list(dict.fromkeys(rubric))
    return {
        "type": "object",
        "properties": {
            "scores": {
                "type": "object",
                "description": f"每一項評分標準的分數，0 到 {MAX_SCORE}",
                "properties": {criterion: {"type": "number"} for criterion in criteria},
                "required": criteria,
                "additionalProperties": False,
            },
            "total": {"type": "number", "description": f"整體的分數，也是 0 到 {MAX_SCORE}"},
            "critique": {"type": "string", "description": "失分的地方，以及要怎麼改"},
        },
        "required": ["scores", "total", "critique"],
        "additionalProperties": False,
    }


def _in_range(answer: dict) -> dict:
    for name, score in [*answer["scores"].items(), ("total", answer["total"])]:
        if not 0 <= score <= MAX_SCORE:  # NaN is not, either
            raise ValueError(f"{name}: not a score from 0 to {MAX_SCORE}")
    return answer


def build_evaluator_optimizer(deps: LoopDeps, args: EvaluatorOptimizerArgs) -> StateGraph:
    schema = evaluation_schema(args.rubric)

    async def evaluate(state: dict) -> Verdict:
        rubric = "\n".join(f"- {criterion}" for criterion in args.rubric)
        prompt = (
            f"{work_to_check(state)}\n\n評分標準：\n{rubric}\n\n"
            f"依每一項評分標準給這個回答 0 到 {MAX_SCORE} 分，再給整體的分數 total，"
            f"同樣是 0 到 {MAX_SCORE} 分，不是各項相加。評分時也要看回答是否符合使用者的要求。"
            "只做評分，不要重寫回答。在 critique 具體寫出失分的地方、要怎麼改。")
        answer = await structured(deps, prompt, schema, _in_range)
        scores = "\n".join(f"- {name}：{score}" for name, score in answer["scores"].items())
        feedback = (f"{answer['critique']}\n\n分數（滿分 {MAX_SCORE}）：\n{scores}\n"
                    f"整體 {answer['total']}，要達到 {args.threshold}")
        return Verdict(answer["total"] >= args.threshold,
                       {"rubric": args.rubric, **answer}, feedback)

    return build_rounds(deps, args.max_rounds, "evaluate", evaluate)


register_graph(
    "graph:evaluator_optimizer", build_evaluator_optimizer, EvaluatorOptimizerArgs,
    "回答後依評分標準評分，總分不夠就依意見修改，直到達到門檻或輪數上限",
    further=further_rounds_input)
