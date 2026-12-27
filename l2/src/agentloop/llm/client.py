"""The LLM interface of the agent loop, and Claude behind it on the official SDK (D3, D4)."""

import json
from collections.abc import Awaitable, Callable
from typing import Any, NotRequired, Protocol, TypedDict

import anthropic
import jsonschema
from referencing import Registry

from agentloop.config import LLMConfig

BETAS = ("server-side-fallback-2026-07-01", "compact-2026-01-12")
_RESENDS = 2
_MAX_ERROR = 500

OnDelta = Callable[[str, str], Awaitable[None]]  # ("text" | "thinking", fragment)


class Usage(TypedDict):
    input_tokens: int
    output_tokens: int


class LLMResponse(TypedDict):
    content: list[dict]  # Anthropic content blocks, to be appended to the history as they are
    stop_reason: str
    usage: Usage
    compacted: bool
    model: str
    json: NotRequired[Any]  # the parsed answer, when an output_schema was given


class LLMError(Exception):
    """The call failed for good. The message never holds a credential."""


class LLMRefusal(LLMError):
    def __init__(self, stop_details: dict | None = None):
        super().__init__("the model refused the request")
        self.stop_details = stop_details


class LLMClient(Protocol):
    async def complete(
        self, *, system: str, messages: list[dict], tools: list[dict],
        on_delta: OnDelta | None = None, effort: str | None = None,
        output_schema: dict | None = None,
    ) -> LLMResponse: ...


def validate_tool_input(schema: dict, value: dict) -> str | None:
    """What is wrong with a tool call's input, or None. Never fetches a remote $ref."""
    try:
        validator = jsonschema.Draft202012Validator(schema, registry=Registry())
        error = jsonschema.exceptions.best_match(validator.iter_errors(value))
    except Exception as broken:
        return f"invalid tool schema: {broken}"[:_MAX_ERROR]
    if error is None:
        return None
    path = ".".join(str(part) for part in error.absolute_path)
    return (f"{path}: {error.message}" if path else error.message)[:_MAX_ERROR]


class _Discard(Exception):
    """A response that cannot be used; the same request may give a good one."""


class AnthropicLLM:
    def __init__(self, cfg: LLMConfig, client: anthropic.AsyncAnthropic | None = None):
        self._cfg = cfg
        self._client = client or anthropic.AsyncAnthropic()

    async def aclose(self) -> None:
        await self._client.close()

    def _request(
        self, system: str, messages: list[dict], tools: list[dict], effort: str | None,
        output_schema: dict | None,
    ) -> dict[str, Any]:
        output_config: dict[str, Any] = {"effort": effort or self._cfg.effort}
        request: dict[str, Any] = {
            "model": self._cfg.model,
            "max_tokens": self._cfg.max_tokens,
            "system": system,
            "messages": messages,
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": output_config,
            "betas": list(BETAS),
        }
        if output_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": output_schema}
        elif tools:
            request["tools"] = [{**tool, "eager_input_streaming": True} for tool in tools]
        if self._cfg.fallbacks is not None:
            request["fallbacks"] = self._cfg.fallbacks
        if self._cfg.compaction:
            request["context_management"] = {"edits": [{"type": "compact_20260112"}]}
        return request

    async def complete(
        self, *, system: str, messages: list[dict], tools: list[dict],
        on_delta: OnDelta | None = None, effort: str | None = None,
        output_schema: dict | None = None,
    ) -> LLMResponse:
        request = self._request(system, messages, tools, effort, output_schema)
        # A resend streams its deltas again; only the returned response counts.
        for resends_left in range(_RESENDS, -1, -1):
            try:
                return await self._once(request, on_delta, output_schema is not None)
            except _Discard as discarded:
                if not resends_left:
                    raise LLMError(f"{discarded}, {_RESENDS + 1} times") from None

    async def _once(
        self, request: dict, on_delta: OnDelta | None, wants_json: bool
    ) -> LLMResponse:
        final = None
        # Each tool_use block's input as sent, by block index: the SDK repairs bad JSON.
        inputs: dict[int, str] = {}
        try:
            manager = self._client.beta.messages.stream(**request)
            stream = await manager.__aenter__()
        except Exception as error:
            raise self._error(error) from None
        try:
            events = aiter(stream)
            while final is None:
                # on_delta is called outside the try: its errors are the caller's own.
                try:
                    event = await anext(events, None)
                    if event is None:
                        final = await stream.get_final_message()
                        continue
                except ValueError:  # the SDK could not parse a tool call's JSON
                    raise _Discard("the model's tool input was not JSON") from None
                except Exception as error:
                    raise self._error(error) from None
                _collect_input(inputs, event)
                if on_delta is not None and event.type in ("text", "thinking"):
                    await on_delta(
                        event.type, event.text if event.type == "text" else event.thinking)
        finally:
            await manager.__aexit__(None, None, None)
        if final.stop_reason == "tool_use":  # the only case in which tools are run
            try:
                for text in filter(None, inputs.values()):
                    json.loads(text)
            except ValueError:
                raise _Discard("the model's tool input was not JSON") from None
        return _response(final, wants_json)

    def _error(self, error: Exception) -> LLMError:
        """Built from known parts only: an SDK or HTTP exception can carry request headers."""
        kind = type(error).__name__
        if isinstance(error, anthropic.APIStatusError):
            text = f"Anthropic API error {error.status_code}: {error.api_message or kind}"
        elif "authentication method" in str(error):
            text = "no Anthropic credentials: set ANTHROPIC_API_KEY"
        else:
            text = f"the Anthropic API call failed: {kind}"
        if self._client.api_key:
            text = text.replace(self._client.api_key, "***")
        return LLMError(text[:_MAX_ERROR])


def _collect_input(inputs: dict[int, str], event: Any) -> None:
    if event.type == "content_block_start" and event.content_block.type == "tool_use":
        inputs[event.index] = ""
    elif event.type == "content_block_delta" and event.delta.type == "input_json_delta":
        if event.index in inputs:
            inputs[event.index] += event.delta.partial_json
    elif event.type == "content_block_stop" and event.incomplete:
        inputs.pop(event.index, None)  # the SDK drops the block from the content too


def _response(final: Any, wants_json: bool) -> LLMResponse:
    if final.stop_reason is None:  # no message_delta: the content is only part of it
        raise LLMError("the response stream ended early")
    if final.stop_reason == "refusal":
        details = final.stop_details
        raise LLMRefusal(None if details is None else details.model_dump(exclude_none=True))
    if final.stop_reason == "schema_enforcement_failed":
        raise _Discard("the output did not match the schema")
    # by_alias: the API's own names ("from" of a fallback block, not the SDK's from_).
    content = [block.model_dump(exclude_none=True, by_alias=True) for block in final.content]
    response = LLMResponse(
        content=content,
        stop_reason=final.stop_reason,
        usage=Usage(input_tokens=final.usage.input_tokens,
                    output_tokens=final.usage.output_tokens),
        compacted=any(block["type"] == "compaction" for block in content),
        model=final.model,
    )
    if wants_json:
        try:
            response["json"] = json.loads(
                "".join(block["text"] for block in content if block["type"] == "text"))
        except ValueError:
            raise _Discard("the output was not JSON") from None
    return response
