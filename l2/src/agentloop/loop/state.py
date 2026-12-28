"""The state every loop graph shares, and how what the user says later joins its history.

The history only grows, but only its present segment is sent to the LLM (conversation). A
graph that wants a new conversation puts its first message's text in `opening`; the segment
begins with the next turn of the agent node. A plain ReAct run has one segment, from 0.
"""

import operator
from collections.abc import Callable, Collection
from typing import Annotated, TypedDict

UNEXECUTED = "使用者修改了指示，工具未執行"
OUTCOME_UNKNOWN = "伺服器中斷，工具可能已執行，請先確認結果"


def _blocks(content: str | list[dict]) -> list[dict]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def append_only(old: list | None, new: list) -> list:
    """The history only grows: a node returns the messages to add, never a rewrite (D3).

    A user message added after a user message joins it, its blocks after the ones there:
    the API wants user and assistant to take turns. One marked opens_segment joins nothing,
    as what is before it is not sent with it; the mark is not kept.
    """
    if not isinstance(new, list):
        raise TypeError(f"messages are added as a list, not {type(new).__name__}")
    messages = list(old or [])
    for message in new:
        if message.get("opens_segment"):
            messages.append({"role": message["role"], "content": message["content"]})
        elif messages and messages[-1]["role"] == message["role"] == "user":
            joined = [*_blocks(messages[-1]["content"]), *_blocks(message["content"])]
            messages[-1] = {"role": "user", "content": joined}
        else:
            messages.append(message)
    return messages


class AgentState(TypedDict):
    messages: Annotated[list[dict], append_only]  # Anthropic messages, as sent
    segment: int  # where in messages the present conversation starts
    opening: str | None  # the first message of the next one, not begun yet
    context_tokens: int  # the size of the present conversation when it was last sent
    said: Annotated[list[str], operator.add]  # the user's texts: the prompt, and later ones
    plan: list[str] | None
    final: str | None  # the answer, once there is one
    # By tool_use id, for the last turn's calls: {approval_id, decision, reason}, or {failed}
    # if a call cannot be made. Whether an approval counts, LoopDeps.approvals says.
    decisions: dict[str, dict]
    round: int


def first_input(prompt: str, *more: str) -> dict:
    """What a thread starts from: the prompt, and what the user has added to it."""
    content = _text_blocks([prompt, *more]) if more else prompt
    return {"messages": [{"role": "user", "content": content}], "segment": 0,
            "opening": None, "context_tokens": 0, "said": [prompt, *more], "plan": None,
            "final": None, "decisions": {}, "round": 0}


def conversation(state: dict) -> list[dict]:
    """What the LLM is sent."""
    if state["opening"] is not None:
        return [{"role": "user", "content": state["opening"]}]
    return state["messages"][state["segment"]:]


def turn_added(state: dict, added: list[dict]) -> dict:
    """The state's update for a turn in conversation(state): it begins the segment, if that
    has not begun."""
    if state["opening"] is None:
        return {"messages": added}
    first = {"role": "user", "content": state["opening"], "opens_segment": True}
    return {"messages": [first, *added], "segment": len(state["messages"]), "opening": None}


def _text_blocks(texts: list[str]) -> list[dict]:
    return [{"type": "text", "text": text} for text in texts]


def tool_calls(message: dict) -> list[dict]:
    if message.get("role") != "assistant" or not isinstance(message.get("content"), list):
        return []
    return [b for b in message["content"] if b["type"] == "tool_use"]


def tool_result(call: dict, text: str, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": call["id"], "content": text,
            "is_error": is_error}


def further_input(
    values: dict, texts: list[str], unknown: Collection[str] = ()
) -> dict:
    """What the user says next in a thread whose state is values. The calls of the last turn
    without a result are answered as not run, or, those in unknown (ids), as perhaps run; and
    an answer given before no longer ends the run."""
    unrun = [tool_result(call, OUTCOME_UNKNOWN if call["id"] in unknown else UNEXECUTED, True)
             for call in tool_calls(values["messages"][-1])]
    message = {"role": "user", "content": [*unrun, *_text_blocks(texts)]}
    return {"messages": [message], "said": texts, "final": None, "decisions": {}}


def perhaps_run(values: dict, needs_approval: Callable[[str, dict], bool]) -> list[str]:
    """For a thread whose process ended while the run was at work: the ids of the calls that
    may have been run without a result. None while a call still had to be approved, as a
    turn's calls are run after all its approvals."""
    messages = values.get("messages")
    calls = tool_calls(messages[-1]) if messages else []
    if not values.get("decisions") and any(
            needs_approval(call["name"], call["input"]) for call in calls):
        return []
    return [call["id"] for call in calls]


def answer_so_far(values: dict) -> str:
    """The answer in a thread's state, or else the text of its last turn that has any."""
    if values.get("final"):
        return values["final"]
    for message in reversed(values.get("messages") or []):
        if message["role"] == "assistant":
            text = "".join(b["text"] for b in _blocks(message["content"]) if b["type"] == "text")
            if text:
                return text
    return ""


def handover(texts: list[str], answer: str) -> str:
    """The first message of a thread that takes over from another (D13)."""
    said = "使用者的指示：\n" + "\n\n".join(texts)
    return f"{said}\n\n先前進行到這裡的回答：\n{answer}" if answer else said
