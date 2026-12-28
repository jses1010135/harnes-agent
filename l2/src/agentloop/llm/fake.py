"""An LLMClient that plays back a script, for tests."""

import copy
import json
from typing import Any, TypedDict

from agentloop.llm.client import (
    ENDED, LLMError, LLMRefusal, LLMResponse, OnDelta, Usage, cut_off)


class FakeTurn(TypedDict, total=False):
    text: str
    thinking: str
    tool_calls: list[dict]  # [{name, input, id?}]
    json: Any
    stop_reason: str
    usage: Usage
    compacted: bool
    context_tokens: int  # usage's input_tokens, if not given
    context_tokens_before: int


class FakeLLM:
    """One turn per call, in order. `requests` holds what each call was given."""

    def __init__(self, script: list[FakeTurn] = ()):
        self._script = list(script)
        self._tool_calls = 0
        self.requests: list[dict] = []

    def load(self, script: list[FakeTurn]) -> None:
        """Add turns to the end of the script."""
        self._script.extend(script)

    async def complete(
        self, *, system: str, messages: list[dict], tools: list[dict],
        on_delta: OnDelta | None = None, effort: str | None = None,
        output_schema: dict | None = None,
    ) -> LLMResponse:
        self.requests.append(copy.deepcopy({
            "system": system, "messages": messages, "tools": tools, "effort": effort,
            "output_schema": output_schema}))
        assert self._script, "FakeLLM: the script is used up"
        turn = self._script.pop(0)
        # The stop reasons AnthropicLLM never returns, it raises here too.
        if turn.get("stop_reason") == "refusal":
            raise LLMRefusal()
        if turn.get("stop_reason") == "schema_enforcement_failed":
            raise LLMError("the output did not match the schema")
        if output_schema is not None and turn.get("stop_reason", "end_turn") not in ENDED:
            raise cut_off(turn["stop_reason"])

        content: list[dict] = []
        if turn.get("compacted"):
            content.append({"type": "compaction", "content": "summary"})
        if thinking := turn.get("thinking"):
            content.append({"type": "thinking", "thinking": thinking, "signature": "fake"})
            if on_delta is not None:
                await on_delta("thinking", thinking)
        texts = [turn["text"]] if turn.get("text") else []
        if "json" in turn:
            texts.append(json.dumps(turn["json"], ensure_ascii=False))
        for text in texts:
            content.append({"type": "text", "text": text})
            if on_delta is not None:
                half = (len(text) + 1) // 2
                for part in (text[:half], text[half:]):
                    if part:
                        await on_delta("text", part)
        calls = turn.get("tool_calls", [])
        for call in calls:
            self._tool_calls += 1
            content.append({"type": "tool_use", "id": call.get("id") or f"toolu_{self._tool_calls}",
                            "name": call["name"], "input": copy.deepcopy(call["input"])})

        response = LLMResponse(
            content=content,
            stop_reason=turn.get("stop_reason") or ("tool_use" if calls else "end_turn"),
            usage=Usage(**turn.get("usage", {"input_tokens": 1, "output_tokens": 1})),
            compacted=bool(turn.get("compacted")),
            context_tokens=0,
            model="fake",
        )
        response["context_tokens"] = turn.get(
            "context_tokens", response["usage"]["input_tokens"])
        if "context_tokens_before" in turn:
            response["context_tokens_before"] = turn["context_tokens_before"]
        if "json" in turn:
            response["json"] = copy.deepcopy(turn["json"])
        return response
