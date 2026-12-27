"""graph:evaluator_optimizer: answer, score against a rubric, improve until the total is enough.

The model gives the scores by short keys, c1, c2 …, as a criterion is free text and may not do
as a property's name for the API. Everywhere else they are by criterion.
"""

from typing import Annotated

from langgraph.graph import StateGraph
from pydantic import AfterValidator, Field

from agentloop.loop.deps import LoopDeps
from agentloop.loop.graphs.registry import register_graph
from agentloop.loop.graphs.rounds import (
    Criterion, RoundsArgs, Verdict, build_rounds, further_rounds_input, work_to_check)
from agentloop.loop.structured import structured

MAX_SCORE = 10


def _each_once(criteria: list[str]) -> list[str]:
    return list(dict.fromkeys(criteria))


class EvaluatorOptimizerArgs(RoundsArgs):
    rubric: Annotated[
        list[Criterion], Field(min_length=1, max_length=20), AfterValidator(_each_once),
    ] = Field(description="評分標準，每一項各得一個分數")
    threshold: float = Field(
        8.0, strict=True, ge=0, le=MAX_SCORE, allow_inf_nan=False,
        description="總分達到多少就通過，0 到 10")


def _keyed(rubric: list[str]) -> dict[str, str]:
    """The criteria by the keys the model uses."""
    return {f"c{i}": criterion for i, criterion in enumerate(rubric, 1)}


def evaluation_schema(rubric: list[str]) -> dict:
    """The API takes no minimum or maximum in a schema: _in_range checks the scores."""
    criteria = _keyed(rubric)
    return {
        "type": "object",
        "properties": {
            "scores": {
                "type": "object",
                "description": f"每一項評分標準的分數，0 到 {MAX_SCORE}",
                "properties": {key: {"type": "number", "description": criterion}
                               for key, criterion in criteria.items()},
                "required": list(criteria),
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
    def parse(answer: dict) -> dict:
        scores = {criterion: answer["scores"][key]
                  for key, criterion in _keyed(args.rubric).items()}
        return _in_range({**answer, "scores": scores})

    async def evaluate(state: dict) -> Verdict:
        rubric = "\n".join(f"{key}. {text}" for key, text in _keyed(args.rubric).items())
        prompt = (
            f"{work_to_check(state)}\n\n評分標準：\n{rubric}\n\n"
            f"依每一項評分標準給這個回答 0 到 {MAX_SCORE} 分，再給整體的分數 total，"
            f"同樣是 0 到 {MAX_SCORE} 分，不是各項相加。評分時也要看回答是否符合使用者的要求。"
            "只做評分，不要重寫回答。在 critique 具體寫出失分的地方、要怎麼改，提到評分標準時寫它的內容，不要寫代號。")
        answer = await structured(deps, prompt, evaluation_schema(args.rubric), parse)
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
