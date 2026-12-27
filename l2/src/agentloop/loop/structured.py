"""An LLM node that answers in JSON: planner, replan, and the checks of the built-in graphs."""

from collections.abc import Callable
from typing import TypeVar

from langgraph.types import interrupt

from agentloop.llm.client import LLMError, validate_tool_input
from agentloop.loop.deps import LoopDeps

_RESENDS = 2  # as for an output the API found not to match its schema (D4)

T = TypeVar("T")


async def stop_at_limit(deps: LoopDeps) -> None:
    """Before each LLM call: pauses the run if it has reached a limit (D11). The node is run
    again from the top when the run is resumed."""
    reason = await deps.limits_check()
    if reason is not None:
        interrupt({"limit": reason})


async def structured(deps: LoopDeps, prompt: str, schema: dict, parse: Callable[[dict], T]) -> T:
    """Ask for JSON of this schema, and give what parse makes of it. parse raises ValueError
    for an answer that will not do, which is then asked for again; LLMError if none does.

    To be called before the node emits anything: a limit ends the node here.
    """
    problem = None
    for _ in range(_RESENDS + 1):
        await stop_at_limit(deps)
        response = await deps.llm.complete(
            system=deps.system, messages=[{"role": "user", "content": prompt}], tools=[],
            output_schema=schema)
        answer = response.get("json")
        problem = validate_tool_input(schema, answer)
        if problem is None:
            try:
                return parse(answer)
            except ValueError as error:
                problem = str(error)
    raise LLMError(f"the model's answer is not valid, {_RESENDS + 1} times: {problem}")
