"""The state every loop graph shares, and how what the user says later joins its history."""

from typing import Annotated, TypedDict

UNEXECUTED = "使用者修改了指示，工具未執行"


def _blocks(content: str | list[dict]) -> list[dict]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def append_only(old: list | None, new: list) -> list:
    """The history only grows: a node returns the messages to add, never a rewrite (D3).

    A user message added after a user message joins it, its blocks after the ones there:
    the API wants user and assistant to take turns.
    """
    if not isinstance(new, list):
        raise TypeError(f"messages are added as a list, not {type(new).__name__}")
    messages = list(old or [])
    for message in new:
        if messages and messages[-1]["role"] == message["role"] == "user":
            joined = [*_blocks(messages[-1]["content"]), *_blocks(message["content"])]
            messages[-1] = {"role": "user", "content": joined}
        else:
            messages.append(message)
    return messages


class AgentState(TypedDict):
    messages: Annotated[list[dict], append_only]  # Anthropic messages, as sent
    plan: list[str] | None
    final: str | None  # the answer, once there is one
    decisions: dict[str, dict]  # approval answers by tool_use id
    round: int


def first_input(prompt: str, *more: str) -> dict:
    """What a thread starts from: the prompt, and what the user has added to it."""
    content = _text_blocks([prompt, *more]) if more else prompt
    return {"messages": [{"role": "user", "content": content}], "plan": None,
            "final": None, "decisions": {}, "round": 0}


def _text_blocks(texts: list[str]) -> list[dict]:
    return [{"type": "text", "text": text} for text in texts]


def tool_calls(message: dict) -> list[dict]:
    if message.get("role") != "assistant" or not isinstance(message.get("content"), list):
        return []
    return [b for b in message["content"] if b["type"] == "tool_use"]


def tool_result(call: dict, text: str, is_error: bool) -> dict:
    return {"type": "tool_result", "tool_use_id": call["id"], "content": text,
            "is_error": is_error}


def further_input(history: list[dict], texts: list[str]) -> dict:
    """What the user says next in a thread. The calls of the last turn that were not run are
    answered as such, and an answer given before no longer ends the run."""
    unrun = [tool_result(call, UNEXECUTED, True) for call in tool_calls(history[-1])]
    message = {"role": "user", "content": [*unrun, *_text_blocks(texts)]}
    return {"messages": [message], "final": None}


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
