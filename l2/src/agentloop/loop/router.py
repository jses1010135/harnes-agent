"""The Router: which loop suits a prompt (D5)."""

from agentloop.llm.client import LLMClient, LLMError, validate_tool_input

ROUTED = ("react", "plan_execute")  # what it chooses from; a graph is the user's to choose
FALLBACK = "react"
FALLBACK_REASON = "Router 失敗，預設 ReAct"
_SYSTEM = (
    "你負責替使用者的工作選擇執行方式。只選擇，不要回答或執行這項工作。"
    "reason 用一句話說明選擇的理由。")


async def route(
    llm: LLMClient, prompt: str, loops: list[dict], *, current: str | None = None
) -> dict:
    """{loop, reason}, the loop one of loops ({name, description?}). Any failure of the LLM,
    and any answer that will not do, gives current, the loop the run has already, or else the
    fallback."""
    failed = {"loop": FALLBACK, "reason": FALLBACK_REASON} if current is None else {
        "loop": current, "reason": f"Router 失敗，維持 {current}"}
    schema = {
        "type": "object",
        "properties": {"loop": {"type": "string", "enum": [loop["name"] for loop in loops]},
                       "reason": {"type": "string"}},
        "required": ["loop", "reason"],
        "additionalProperties": False,
    }
    offered = "\n".join(f"- {loop['name']}：{loop.get('description') or ''}" for loop in loops)
    question = f"可用的執行方式：\n{offered}\n\n使用者的工作：\n{prompt}"
    try:
        response = await llm.complete(
            system=_SYSTEM, messages=[{"role": "user", "content": question}], tools=[],
            effort="low", output_schema=schema)
    except LLMError:
        return failed
    choice = response.get("json")
    if validate_tool_input(schema, choice) is not None:
        return failed
    return {"loop": choice["loop"], "reason": choice["reason"]}
