"""The LLM interface of the agent loop, and Claude behind it on the official SDK (D3, D4)."""

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, NotRequired, Protocol, TypedDict

import anthropic
import jsonschema
from anthropic.lib.credentials import WorkloadIdentityError
from referencing import Registry

from agentloop.config import LLMConfig

log = logging.getLogger(__name__)

ENDED = ("end_turn", "stop_sequence")  # the stop reasons of an answer that is whole
BETAS = ("server-side-fallback-2026-07-01", "compact-2026-01-12")
_RESENDS = 2
# Read: how long the stream may be silent, before its first event too. The SDK's 10 minutes
# would keep a stop waiting that long for a connection that is dead.
_TIMEOUT = anthropic.Timeout(120, connect=10)
_SDK_RETRIES = 2  # of a request that brought no response
_MAX_ERROR = 500
# How the SDK's ValueError for a tool call's input it cannot parse begins.
_BAD_TOOL_JSON = "Unable to parse tool parameter JSON"
# The API's 400 for a thinking block whose system prompt, tools or earlier messages are not
# those it was made with. It has no error code; this sentence is what the API's documentation
# says to go by. The beta is that of the setting that has such blocks left out.
_FOREIGN_THINKING = "The block is bound to a different conversation"
_BINDING_BETA = "thinking-binding-controls-2026-08-01"

OnDelta = Callable[[str, str], Awaitable[None]]  # ("text" | "thinking", fragment)


class Usage(TypedDict):
    input_tokens: int  # neither read from the cache nor written to it
    output_tokens: int
    cache_read_input_tokens: NotRequired[int]
    cache_creation_input_tokens: NotRequired[int]


class LLMResponse(TypedDict):
    content: list[dict]  # Anthropic content blocks, to be appended to the history as they are
    stop_reason: str
    usage: Usage
    compacted: bool
    context_tokens: int  # the size of what the model was given last, cached input too
    context_tokens_before: NotRequired[int]  # and before it was compacted, if that is known
    model: str
    json: NotRequired[Any]  # the parsed answer, when an output_schema was given


class LLMError(Exception):
    """The call failed for good. The message never holds a credential."""


class LLMRefusal(LLMError):
    def __init__(self, stop_details: dict | None = None):
        super().__init__("the model refused the request")
        self.stop_details = stop_details


def cut_off(stop_reason: str) -> LLMError:
    """For a response without tool calls whose stop reason is not in ENDED: a fragment, or
    nothing at all, is not to pass for the answer."""
    return LLMError(f"output truncated ({stop_reason})")


class _ForeignThinking(LLMError):
    """The API refused the request for _FOREIGN_THINKING."""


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

    def __init__(self, message: str, spent: Any = None):
        super().__init__(message)
        self.usage = _usage(spent)  # billed all the same


class AnthropicLLM:
    """Claude, with the credentials the SDK finds: ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or
    a profile as `ant auth login` leaves one. The client is made with the first call, so that
    their lack is an LLMError; without any that work it is made anew with the next call."""

    def __init__(self, cfg: LLMConfig, client: anthropic.AsyncAnthropic | None = None):
        self._cfg = cfg
        self._client = client

    async def aclose(self) -> None:
        if self._client is not None:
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
            # An agent's: its next request repeats all of this one. The others are made once.
            request["cache_control"] = {"type": "ephemeral"}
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
        # A resend streams its deltas again; only the returned response counts, but the
        # usage is that of every response.
        discarded_usage: list[Usage] = []
        for resends_left in range(_RESENDS, -1, -1):
            try:
                try:
                    response = await self._once(request, on_delta, output_schema is not None)
                except _ForeignThinking as refused:
                    if _BINDING_BETA in request["betas"]:
                        raise
                    # Better without that thinking than not at all. Only on this request: it
                    # must not hide that a thread's prefix changes.
                    log.warning("sent again without the thinking the API refuses: %s", refused)
                    request = _without_foreign_thinking(request)
                    response = await self._once(request, on_delta, output_schema is not None)
                response["usage"] = _total([*discarded_usage, response["usage"]])
                return response
            except _Discard as discarded:
                discarded_usage.append(discarded.usage)
                if not resends_left:
                    raise LLMError(f"{discarded}, {_RESENDS + 1} times") from None

    async def _once(
        self, request: dict, on_delta: OnDelta | None, wants_json: bool
    ) -> LLMResponse:
        final = None
        # Each tool_use block's input as sent, by block index: the SDK repairs bad JSON.
        inputs: dict[int, str] = {}
        try:
            if self._client is None:
                self._client = anthropic.AsyncAnthropic(
                    timeout=_TIMEOUT, max_retries=_SDK_RETRIES)
            manager = self._client.beta.messages.stream(**request)
            stream = await manager.__aenter__()
        except Exception as error:
            failure = self._error(error)
            if _concerns_credentials(error):
                self._client = None  # not closed: another call may still be using it
            raise failure from None
        try:
            events = aiter(stream)
            while final is None:
                # on_delta is called outside the try: its errors are the caller's own.
                try:
                    event = await anext(events, None)
                    if event is None:
                        final = await stream.get_final_message()
                        continue
                except ValueError as error:
                    if not str(error).startswith(_BAD_TOOL_JSON):
                        raise self._error(error) from None
                    raise _Discard("the model's tool input was not JSON",
                                   _snapshot_usage(stream)) from None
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
                raise _Discard("the model's tool input was not JSON", final.usage) from None
        return _response(final, wants_json)

    def _error(self, error: Exception) -> LLMError:
        """Built from known parts only: an SDK or HTTP exception can carry request headers."""
        kind = type(error).__name__
        if isinstance(error, anthropic.APIStatusError) and error.status_code < 400:
            # An error event in a stream that began well: the status says nothing.
            text = (f"Anthropic API error ({error.type or 'in the stream'}): "
                    f"{error.api_message or kind}")
        elif isinstance(error, anthropic.APIStatusError):
            text = f"Anthropic API error {error.status_code}: {error.api_message or kind}"
        elif isinstance(error, anthropic.CredentialsError):  # says which file, not what is in it
            text = f"the Anthropic credentials cannot be loaded: {error}"
        elif isinstance(error, WorkloadIdentityError):  # which may quote the server's answer
            text = "the Anthropic login is refused: run `ant auth login` again"
        elif _concerns_credentials(error):
            text = "no Anthropic credentials: run `ant auth login` or set ANTHROPIC_API_KEY"
        else:
            text = f"the Anthropic API call failed: {kind}"
        for secret in (getattr(self._client, "api_key", None),
                       getattr(self._client, "auth_token", None)):
            if secret:
                text = text.replace(secret, "***")
        foreign = (isinstance(error, anthropic.BadRequestError)
                   and _FOREIGN_THINKING in (error.api_message or ""))
        return (_ForeignThinking if foreign else LLMError)(text[:_MAX_ERROR])


def _without_foreign_thinking(request: dict) -> dict:
    return {**request, "betas": [*request["betas"], _BINDING_BETA],
            "thinking": {**request["thinking"],
                         "block_binding": {"prefix_mismatch_behavior": "drop_block"}}}


def _concerns_credentials(error: Exception) -> bool:
    return (isinstance(error, (anthropic.CredentialsError, WorkloadIdentityError))
            or isinstance(error, TypeError) and "authentication method" in str(error))


def _collect_input(inputs: dict[int, str], event: Any) -> None:
    if event.type == "content_block_start" and event.content_block.type == "tool_use":
        inputs[event.index] = ""
    elif event.type == "content_block_delta" and event.delta.type == "input_json_delta":
        if event.index in inputs:
            inputs[event.index] += event.delta.partial_json
    elif event.type == "content_block_stop" and event.incomplete:
        inputs.pop(event.index, None)  # the SDK drops the block from the content too


def _usage(usage: Any) -> Usage:
    """What a response cost. The iterations, when reported, also hold what the top-level
    counts leave out: compaction, and the attempts before a fallback."""
    if usage is None:
        return _total([])
    return _total([
        Usage(input_tokens=part.input_tokens, output_tokens=part.output_tokens,
              cache_read_input_tokens=part.cache_read_input_tokens or 0,
              cache_creation_input_tokens=part.cache_creation_input_tokens or 0)
        for part in getattr(usage, "iterations", None) or [usage]])


def _input_size(part: Any) -> int:
    return (part.input_tokens + (part.cache_read_input_tokens or 0)
            + (part.cache_creation_input_tokens or 0))


def _context_sizes(usage: Any) -> dict[str, int]:
    """The context_tokens fields. A compaction's own usage is no size of the context, before
    or after it, and neither is an advisor's."""
    parts = getattr(usage, "iterations", None) or []
    sampled = [i for i, p in enumerate(parts) if p.type in ("message", "fallback_message")]
    sizes = {"context_tokens": _input_size(parts[sampled[-1]] if sampled else usage)}
    compacted = max((i for i, p in enumerate(parts) if p.type == "compaction"), default=0)
    if earlier := [i for i in sampled if i < compacted]:
        sizes["context_tokens_before"] = _input_size(parts[earlier[-1]])
    return sizes


def _total(usages: list[Usage]) -> Usage:
    return Usage(**{key: sum(u[key] for u in usages) for key in Usage.__annotations__})


def _snapshot_usage(stream: Any) -> Any:
    """The usage a stream that broke off had reported, if any."""
    try:
        return stream.current_message_snapshot.usage
    except (AssertionError, AttributeError):  # nothing had arrived
        return None


def _response(final: Any, wants_json: bool) -> LLMResponse:
    if final.stop_reason is None:  # no message_delta: the content is only part of it
        raise LLMError("the response stream ended early")
    if final.stop_reason == "refusal":
        details = final.stop_details
        raise LLMRefusal(None if details is None else details.model_dump(exclude_none=True))
    if final.stop_reason == "schema_enforcement_failed":
        raise _Discard("the output did not match the schema", final.usage)
    if wants_json and final.stop_reason not in ENDED:
        raise cut_off(final.stop_reason)  # a resend would be cut too
    # by_alias: the API's own names ("from" of a fallback block, not the SDK's from_).
    content = [block.model_dump(exclude_none=True, by_alias=True) for block in final.content]
    response = LLMResponse(
        content=content,
        stop_reason=final.stop_reason,
        usage=_usage(final.usage),
        # A compaction block without content is a compaction that failed.
        compacted=any(
            block["type"] == "compaction" and block.get("content") is not None
            for block in content),
        **_context_sizes(final.usage),
        model=final.model,
    )
    if wants_json:
        try:
            response["json"] = json.loads(
                "".join(block["text"] for block in content if block["type"] == "text"))
        except ValueError:
            raise _Discard("the output was not JSON", final.usage) from None
    return response
