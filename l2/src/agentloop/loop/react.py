"""The ReAct loop: agent → (approve) → tools → agent, until the model answers.

The history is only added to (D3). A turn is appended as the model gave it, except that
before a turn's last fallback block the blocks the API says not to send back are left
out, and their tool calls are never run.
"""

import json
import uuid

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agentloop.llm.client import validate_tool_input
from agentloop.loop.deps import LoopDeps
from agentloop.loop.state import AgentState
from agentloop.mcp.tool_gateway import ToolInfo

TRUNCATED_CALL = "工具呼叫未完成（輸出被截斷）"
_SUMMARY = 200  # characters of arguments or results in a tool event


def sendable(content: list[dict]) -> list[dict]:
    """The blocks of a response that go back to the API.

    Before the last fallback block: thinking, tool_use, a server_tool_use without its
    result and any other model-internal block are left out; text, compaction, fallback
    blocks and paired server tool blocks stay. Everything after it stays.
    """
    boundary = max((i for i, b in enumerate(content) if b["type"] == "fallback"), default=None)
    if boundary is None:
        return content
    before = content[:boundary]
    answered = {b.get("tool_use_id") for b in before if b["type"].endswith("_tool_result")}
    kept = [
        b for b in before
        if b["type"] in ("text", "compaction", "fallback") or b["type"].endswith("_tool_result")
        or (b["type"] == "server_tool_use" and b.get("id") in answered)
    ]
    return kept + content[boundary:]


def _calls(message: dict) -> list[dict]:
    if message.get("role") != "assistant" or not isinstance(message.get("content"), list):
        return []
    return [b for b in message["content"] if b["type"] == "tool_use"]


def _text(blocks: list[dict], kind: str) -> str:
    return "".join(b.get(kind) or "" for b in blocks if b["type"] == kind)


def _summary(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _SUMMARY else text[:_SUMMARY] + "…"


def _result(call: dict, text: str, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": call["id"], "content": text,
            "is_error": is_error}


def build_react(deps: LoopDeps) -> StateGraph:
    def listed() -> dict[str, ToolInfo]:
        return {t["name"]: t for t in deps.tools.tools(for_subagent=deps.for_subagent)}

    async def agent(state: AgentState) -> dict:
        reason = await deps.limits_check()
        if reason is not None:
            interrupt({"limit": reason})
        await deps.tools.refresh()
        tools = [{"name": t["name"], "description": t["description"],
                  "input_schema": t["input_schema"]} for t in listed().values()]
        step_id = uuid.uuid4().hex

        async def on_delta(kind: str, text: str) -> None:
            event = "llm.token" if kind == "text" else "llm.thinking"
            await deps.emit(event, {"step_id": step_id, "text": text, "final": False})

        response = await deps.llm.complete(
            system=deps.system, messages=state["messages"], tools=tools, on_delta=on_delta)
        content = sendable(response["content"])
        if thinking := _text(content, "thinking"):
            await deps.emit("llm.thinking", {"step_id": step_id, "text": thinking, "final": True})
        text = _text(content, "text")
        if text:
            await deps.emit("llm.token", {"step_id": step_id, "text": text, "final": True})
        await deps.emit("progress", {"mode": "activity", "label": "思考中"})

        added = [{"role": "assistant", "content": content}] if content else []
        calls = [b for b in content if b["type"] == "tool_use"]
        if not calls:
            return {"messages": added, "final": text}
        if response["stop_reason"] != "tool_use":
            # Cut off (max_tokens or the like): the calls are not run, but each needs a
            # result for the history to be valid, and the model goes on from there.
            results = [_result(call, TRUNCATED_CALL, True) for call in calls]
            return {"messages": [*added, {"role": "user", "content": results}]}
        return {"messages": added}

    def after_agent(state: AgentState) -> str:
        calls = _calls(state["messages"][-1]) if state["messages"] else []
        if not calls:
            return "agent" if state["messages"] and state["final"] is None else END
        if any(deps.tools.needs_approval(c["name"], c["input"]) for c in calls):
            return "approve"
        return "tools"

    async def approve(state: AgentState) -> dict:
        """No side effects: asks for each call that needs it, one interrupt per call."""
        infos = listed()
        decisions = dict(state["decisions"])
        for call in _calls(state["messages"][-1]):
            if call["id"] in decisions:
                continue
            if not deps.tools.needs_approval(call["name"], call["input"]):
                continue
            info = infos.get(call["name"])
            decisions[call["id"]] = interrupt({
                "approval_id": str(uuid.uuid5(uuid.NAMESPACE_URL, call["id"])),
                "tool": call["name"],
                "server": info["server"] if info else call["name"].partition("__")[0],
                "args": call["input"],
            })
        return {"decisions": decisions}

    async def run_call(call: dict, infos: dict[str, ToolInfo], decision: dict | None) -> dict:
        name, args = call["name"], call["input"]
        if deps.tools.needs_approval(name, args):
            if decision is None:
                return _result(call, "錯誤：這個工具呼叫沒有經過核准", True)
            if decision.get("decision") != "approve":
                return _result(call, f"使用者拒絕：{decision.get('reason') or ''}", True)
        info = infos.get(name)
        problem = None if info is None else validate_tool_input(info["input_schema"], args)
        if problem is not None:
            await deps.emit("tool.error", {"tool": name, "args": _summary(args),
                                           "code": "INVALID_ARGUMENT", "message": problem})
            text = f"錯誤 INVALID_ARGUMENT: 參數不符合工具的 schema：{problem}"
            return _result(call, text, True)
        await deps.emit("tool.started", {"tool": name, "args": _summary(args)})
        result = await deps.tools.call(name, args)
        if result["is_error"]:
            error = result["error"] or {}
            await deps.emit("tool.error", {
                "tool": name, "args": _summary(args), "code": error.get("code"),
                "message": _summary(error.get("message") or result["text"])})
        else:
            await deps.emit("tool.finished", {
                "tool": name, "args": _summary(args), "result": _summary(result["text"])})
        return _result(call, result["text"], result["is_error"])

    async def tools(state: AgentState) -> dict:
        """Every call of the last turn, in order; their results are one user message."""
        infos = listed()
        calls = _calls(state["messages"][-1])
        results = [await run_call(call, infos, state["decisions"].get(call["id"]))
                   for call in calls]
        names = "、".join(dict.fromkeys(call["name"] for call in calls))
        await deps.emit("progress", {"mode": "activity", "label": f"執行 {names}"})
        return {"messages": [{"role": "user", "content": results}]}

    graph = StateGraph(AgentState)
    graph.add_node("agent", agent)
    graph.add_node("approve", approve)
    graph.add_node("tools", tools)
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent, ["agent", "approve", "tools", END])
    graph.add_edge("approve", "tools")
    graph.add_edge("tools", "agent")
    return graph
