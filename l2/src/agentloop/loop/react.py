"""The ReAct loop: agent → (approve) → tools → agent, until the model answers.

The approve node asks for every approval of the turn at once, in one interrupt, which is
answered once, with every decision. The tools node runs nothing while a call lacks an
approval that still counts (LoopDeps.approvals): it goes back to approve, which asks again.
A sub-agent never gets to approve: a call that needs an approval is refused to it.

The history is only added to (D3). A turn is appended as the model gave it, except that
before a turn's last fallback block the blocks the API says not to send back are left
out, and their tool calls are never run.

add_react puts the three nodes into any graph, as plan_execute and the built-in graphs do:
there are no subgraphs, so each node stays a step of the run, with its commit, its limits
check, its stop and edit point and its approvals.
"""

import json
import uuid

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agentloop.llm.client import ENDED, cut_off, validate_tool_input
from agentloop.loop.deps import LoopDeps
from agentloop.loop.state import AgentState, conversation, tool_calls, tool_result, turn_added
from agentloop.loop.structured import stop_at_limit
from agentloop.loop.subagent import SPAWN, SubagentError, spawn_tool
from agentloop.mcp.tool_gateway import (
    CallWithdrawn, ToolCallError, ToolErrorInfo, ToolInfo, ToolResult, truncated)

TRUNCATED_CALL = "工具呼叫未完成（輸出被截斷）"
REPEATED_ID = "工具呼叫的 id 重複，這一輪的工具都沒有執行，請重新呼叫"
VOIDED_CALL = "核准已作廢，工具未執行"
UNSEEN_EDIT = "修改沒有預覽或 expected_hash，工具未執行"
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


def _text(blocks: list[dict], kind: str) -> str:
    return "".join(b.get(kind) or "" for b in blocks if b["type"] == kind)


def _summary(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _SUMMARY else text[:_SUMMARY] + "…"


def _failed(code: str | None, message: str, text: str) -> dict:
    """Why a call cannot be made, for the state's decisions."""
    return {"failed": {"code": code, "message": message, "text": text}}


def _invalid(problem: str) -> dict:
    return _failed("INVALID_ARGUMENT", problem,
                   f"錯誤 INVALID_ARGUMENT: 參數不符合工具的 schema：{problem}")


def _failure_of(result: ToolResult) -> dict:
    detail = result["error"] or {}
    return _failed(detail.get("code"), detail.get("message") or result["text"], result["text"])


def _unique(content: list[dict]) -> list[dict]:
    """Without the calls that repeat an earlier one's id: the API takes no such history."""
    seen: set[str] = set()
    kept = []
    for block in content:
        if block["type"] == "tool_use":
            if block["id"] in seen:
                continue
            seen.add(block["id"])
        kept.append(block)
    return kept


def _trimmed(content: list[dict]) -> list[dict]:
    """Without the thinking it ends in, if any (a repeated call left out, or a turn cut off):
    the API takes no assistant message that ends so."""
    end = len(content)
    while end and content[end - 1]["type"] in ("thinking", "redacted_thinking"):
        end -= 1
    return content[:end]


def _file_of(uri: str) -> str:
    """The path in code://repo/PATH#symbol, as L3 names the file in base_hashes."""
    return uri.partition("://")[2].partition("#")[0].partition("/")[2]


def _listed(deps: LoopDeps) -> dict[str, ToolInfo]:
    """The tools the run may use now, by name."""
    infos = {t["name"]: t for t in deps.tools.tools(for_subagent=deps.for_subagent)}
    if deps.spawn is not None:
        infos[SPAWN] = spawn_tool()
    return infos


def definitions(deps: LoopDeps) -> list[dict]:
    """The tools as the model is told of them. To be asked for once per thread and kept: the
    API refuses a thread's thinking blocks if the tools sent before them have changed. They
    allow nothing: whether a call may run is decided when it is made."""
    return [{"name": t["name"], "description": t["description"],
             "input_schema": t["input_schema"]} for t in _listed(deps).values()]


def build_react(deps: LoopDeps) -> StateGraph:
    graph = StateGraph(AgentState)
    add_react(graph, deps)
    graph.add_edge(START, "agent")
    return graph


def add_react(
    graph: StateGraph, deps: LoopDeps, *, then: str = END, activity: bool = True
) -> None:
    """Add the nodes agent, approve and tools, and the edges between them. The graph's state
    extends AgentState; the caller leads to "agent", which goes on with the conversation, or
    begins a new one if the state has an `opening`. When the model has answered, its text is
    in `final` and the graph goes to `then`. activity: whether to report the nodes' own
    progress."""
    async def working(label: str) -> None:
        if activity:
            await deps.emit("progress", {"mode": "activity", "label": label})

    def barred(name: str) -> bool:
        """Whether this run may not use the tool, whatever the arguments: spawn_subagent where
        none may be started, and for a sub-agent what needs an approval, a dry run of code_edit
        as well."""
        if name == SPAWN:
            return deps.spawn is None
        return deps.for_subagent and deps.tools.needs_approval(name, {})

    def needs_approval(call: dict) -> bool:
        if deps.for_subagent or call["name"] == SPAWN:
            return False  # the one is barred, the other is L2's own
        return deps.tools.needs_approval(call["name"], call["input"])

    async def agent(state: AgentState) -> dict:
        await stop_at_limit(deps)
        step_id = uuid.uuid4().hex

        async def on_delta(kind: str, text: str) -> None:
            event = "llm.token" if kind == "text" else "llm.thinking"
            await deps.emit(event, {"step_id": step_id, "text": text, "final": False})

        response = await deps.llm.complete(
            system=deps.system, messages=conversation(state), tools=deps.definitions,
            on_delta=on_delta)
        answered = sendable(response["content"])
        unique = _unique(answered)
        content = _trimmed(unique)
        calls = [b for b in content if b["type"] == "tool_use"]
        if not calls and response["stop_reason"] not in ENDED:
            raise cut_off(response["stop_reason"])
        size = response["context_tokens"]
        if response["compacted"]:
            before = 0 if state["opening"] is not None else state.get("context_tokens")
            await deps.emit("context.compacted", {
                "before": before or response.get("context_tokens_before") or 0, "after": size})
        if thinking := _text(answered, "thinking"):
            await deps.emit("llm.thinking", {"step_id": step_id, "text": thinking, "final": True})
        text = _text(content, "text")
        if text:
            await deps.emit("llm.token", {"step_id": step_id, "text": text, "final": True})
        await working("思考中")

        def turn(*added: dict) -> dict:
            return {**turn_added(state, list(added)), "context_tokens": size}

        added = [{"role": "assistant", "content": content}] if content else []
        if not calls:
            return {**turn(*added), "final": text}
        unfinished = response["stop_reason"] != "tool_use"
        if unfinished or len(unique) < len(answered):
            # Cut off (max_tokens or the like), or ids that do not tell the calls apart: they
            # are not run, but each needs a result for the history to be valid, and the model
            # goes on from there.
            text = TRUNCATED_CALL if unfinished else REPEATED_ID
            results = [tool_result(call, text, True) for call in calls]
            return turn(*added, {"role": "user", "content": results})
        await deps.tools.refresh()  # what the calls need is decided by what is listed now
        return turn(*added)

    def after_agent(state: AgentState) -> str:
        calls = tool_calls(state["messages"][-1]) if state["messages"] else []
        if not calls:
            return "agent" if state["messages"] and state["final"] is None else then
        if any(needs_approval(call) for call in calls):
            return "approve"
        return "tools"

    async def previewed(info: ToolInfo, args: dict) -> dict:
        """What a dry run of code_edit says of the edit, {preview, send}: send is the call to
        make once approved, bound to the file as it was seen. Or {failed}."""
        try:
            result = await deps.tools.call_raw(
                info["server"], info["tool"], {**args, "dry_run": True})
        except ToolCallError as error:
            failure = _failure_of(error.result)
            if failure["failed"]["code"] == "TIMEOUT":  # which speaks of a call that acts
                message = "預演沒有及時完成，檔案沒有修改"
                return _failed("TIMEOUT", message, f"錯誤 TIMEOUT: {message}（可以重試）")
            return failure
        hashes = result.get("base_hashes") or {}
        preview = {"diff": result.get("diff"), "files": result.get("files"),
                   "base_hashes": hashes}
        if result.get("truncated"):
            preview["truncated"] = True
        send = {**args, "dry_run": False}
        # An undo takes no expected_hash: L3 checks the hashes of the edit it takes back.
        if args.get("expected_hash") is None and args.get("op") != "undo":
            send["expected_hash"] = hashes.get(_file_of(args.get("uri") or ""))
            if send["expected_hash"] is None:
                message = "預演沒有回傳這個檔案的 base_hash，無法確認要修改的內容"
                return _failed("INTERNAL", message, f"錯誤 INTERNAL: {message}")
        return {"preview": preview, "send": send}

    async def to_ask(calls: list[dict]) -> dict:
        """What the turn needs approvals for (see Approvals). Changes nothing: a call of
        code_edit is only tried out. A tool not listed is not asked about: how to ask, and
        what to send, is not known."""
        await deps.tools.refresh()
        infos = _listed(deps)
        approvals, failed = [], {}
        for call in calls:
            name, args = call["name"], call["input"]
            if not needs_approval(call):
                continue
            info = infos.get(name)
            if info is None:
                found = _failure_of(deps.tools.missing(name))
            elif (problem := validate_tool_input(info["input_schema"], args)) is not None:
                found = _invalid(problem)
            elif info["approval"] == "unless_dry_run":
                found = await previewed(info, args)
            else:
                found = {"send": args}
            if "failed" in found:
                failed[call["id"]] = found
                continue
            approvals.append({
                "approval_id": str(uuid.uuid4()), "tool_use_id": call["id"], "tool": name,
                "server": info["server"], "args": args, **found})
        return {"calls": [call["id"] for call in calls], "approvals": approvals,
                "failed": failed}

    async def approve(state: AgentState) -> dict:
        """Asks the user. LangGraph runs it from the top again with the answer: what was
        asked is then taken from the round, not made anew."""
        calls = tool_calls(state["messages"][-1])
        ask = deps.approvals.asked([call["id"] for call in calls]) or await to_ask(calls)
        decisions = dict(ask["failed"])
        if ask["approvals"]:
            ids = {a["approval_id"] for a in ask["approvals"]}
            answer = interrupt(ask)
            while not (isinstance(answer, dict) and answer.keys() == ids):
                # An earlier round's, which LangGraph keeps with the checkpoint.
                answer = interrupt(ask)
            for a in ask["approvals"]:
                decisions[a["tool_use_id"]] = {
                    "approval_id": a["approval_id"], **answer[a["approval_id"]]}
        return {"decisions": decisions}

    def lacks_approval(call: dict, decision: dict) -> bool:
        return ("failed" not in decision and needs_approval(call)
                and not deps.approvals.holds(decision.get("approval_id"), call))

    def sendable_edit(name: str, used: dict) -> bool:
        """An edit that can be previewed is sent only if the user saw one, bound to the file
        as it was then. to_ask sees to that; this is for the case that it did not."""
        info = _listed(deps).get(name)
        if info is not None and info["approval"] != "unless_dry_run":
            return True
        send = used["send"]
        return info is not None and used["previewed"] and (
            send.get("op") == "undo" or send.get("expected_hash") is not None)

    async def spawned(args: dict) -> ToolResult:
        try:
            text = await deps.spawn(args["task"], args.get("loop", "react"))
        except SubagentError as error:
            text = truncated(str(error))
            return ToolResult(text=text, is_error=True, error=ToolErrorInfo(
                code=error.code, message=text, hint=""))
        return ToolResult(text=truncated(text), is_error=False, error=None)

    async def run_call(
        call: dict, infos: dict[str, ToolInfo], decision: dict, calls_made: bool
    ) -> tuple[dict, bool]:
        """(the call's result, whether it was made). calls_made: whether one was before it."""
        name, args = call["name"], call["input"]
        info = infos.get(name)
        failed = decision.get("failed")
        if barred(name):
            message = f"沒有這個工具：{name[:_SUMMARY]}"
            failed = _failed("NOT_FOUND", message, f"錯誤 NOT_FOUND: {message}")["failed"]
        if failed is None and info is not None:
            problem = validate_tool_input(info["input_schema"], args)
            failed = None if problem is None else _invalid(problem)["failed"]
        if failed is not None:
            await deps.emit("tool.error", {
                "tool": name, "args": _summary(args), "code": failed["code"],
                "message": _summary(failed["message"])})
            return tool_result(call, failed["text"], True), False
        approval_id, claim = decision.get("approval_id"), None
        if decision or needs_approval(call):
            if deps.approvals.state(approval_id) == "reject" and (
                    used := deps.approvals.use(approval_id, call)):
                return tool_result(call, f"使用者拒絕：{used['reason'] or ''}", True), False
            if not deps.approvals.holds(approval_id, call):
                return tool_result(call, VOIDED_CALL, True), False

            async def claim() -> dict:
                """Uses the approval, unless it is void by now: it was still good before
                tool.started was stored, but only this counts. Awaits nothing, as the call is
                sent on its return."""
                used = deps.approvals.use(approval_id, call)
                if used is None or used["decision"] != "approve":
                    raise CallWithdrawn(VOIDED_CALL)
                if not sendable_edit(name, used):
                    raise CallWithdrawn(UNSEEN_EDIT)
                return used["send"]
        await working(f"執行 {name}")
        await deps.emit("tool.started", {"tool": name, "args": _summary(args)})
        await deps.announce(calls_made)
        try:
            if name == SPAWN:
                result = await spawned(args)
            else:
                result = await deps.tools.call(name, args, claim=claim)
        except CallWithdrawn as withdrawn:
            await deps.emit("tool.error", {
                "tool": name, "args": _summary(args), "code": "WITHDRAWN",
                "message": str(withdrawn)})
            return tool_result(call, str(withdrawn), True), False
        if result["is_error"]:
            error = result["error"] or {}
            await deps.emit("tool.error", {
                "tool": name, "args": _summary(args), "code": error.get("code"),
                "message": _summary(error.get("message") or result["text"])})
        else:
            await deps.emit("tool.finished", {
                "tool": name, "args": _summary(args), "result": _summary(result["text"])})
        return tool_result(call, result["text"], result["is_error"]), True

    async def tools(state: AgentState) -> dict:
        """Every call of the last turn, in order; their results are one user message. None
        of them, if one lacks an approval: the turn goes back to approve."""
        infos = _listed(deps)
        calls = tool_calls(state["messages"][-1])
        decisions = state["decisions"]
        if any(lacks_approval(call, decisions.get(call["id"]) or {}) for call in calls):
            return {"decisions": {}}
        results, calls_made = [], False
        for call in calls:
            result, made = await run_call(
                call, infos, decisions.get(call["id"]) or {}, calls_made)
            results.append(result)
            calls_made = calls_made or made
        return {"messages": [{"role": "user", "content": results}], "decisions": {}}

    def after_tools(state: AgentState) -> str:
        return "approve" if tool_calls(state["messages"][-1]) else "agent"

    graph.add_node("agent", agent)
    graph.add_node("approve", approve)
    graph.add_node("tools", tools)
    graph.add_conditional_edges("agent", after_agent, ["agent", "approve", "tools", then])
    graph.add_edge("approve", "tools")
    graph.add_conditional_edges("tools", after_tools, ["approve", "agent"])
