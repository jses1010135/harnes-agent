"""The LLM client over a faked SDK (nothing here touches the network), and FakeLLM."""

import inspect
import json
import os
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from anthropic import AsyncAnthropic
from anthropic._error_classes import make_status_error
from anthropic.lib.credentials import WorkloadIdentityError
from anthropic.resources.beta.messages.messages import AsyncMessages
from anthropic.types.beta import BetaMessage

from agentloop.config import L2Config, LLMConfig
from agentloop.llm.client import (
    AnthropicLLM,
    LLMError,
    LLMRefusal,
    validate_tool_input,
)
from agentloop.llm.fake import FakeLLM

TOOL = {"name": "l3__search", "description": "", "input_schema": {"type": "object"}}
SCHEMA = {"type": "object", "properties": {"loop": {"type": "string"}}, "required": ["loop"],
          "additionalProperties": False}


def _message(content=({"type": "text", "text": "ok"},), stop_reason="end_turn", **extra):
    return BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
        "content": list(content), "stop_reason": stop_reason,
        "usage": {"input_tokens": 7, "output_tokens": 3}, **extra})


class _Stream:
    """Stands in for the SDK's stream manager: its events, then its final message."""

    def __init__(self, events, final, error, snapshot=None):
        self.events, self.final, self.error = events, final, error
        self.current_message_snapshot = snapshot

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def __aiter__(self):
        for event in self.events:
            yield event
        if self.error is not None:
            raise self.error

    async def get_final_message(self):
        return self.final


@pytest.fixture
def sdk(monkeypatch):
    """Replace beta.messages.stream. Each call takes the next of sdk.replies."""
    real = inspect.signature(AsyncMessages.stream)
    fake = SimpleNamespace(calls=[], replies=[])

    def stream(self, **kwargs):
        real.bind(self, **kwargs)  # only what the installed SDK accepts
        fake.calls.append(kwargs)
        reply = fake.replies.pop(0) if fake.replies else {}
        return _Stream(reply.get("events", []), reply.get("final") or _message(),
                       reply.get("error"), reply.get("snapshot"))

    monkeypatch.setattr(AsyncMessages, "stream", stream)
    return fake


@pytest.fixture
async def llm():
    llm = AnthropicLLM(L2Config().llm, client=AsyncAnthropic(api_key="sk-test-secret"))
    yield llm
    await llm.aclose()


async def _complete(llm, **kwargs):
    return await llm.complete(**{"system": "s", "messages": [], "tools": [], **kwargs})


def _collector():
    deltas = []

    async def on_delta(kind, text):
        deltas.append((kind, text))

    return deltas, on_delta


# -- the request (D3)

async def test_anthropic_request_shape(sdk, llm):
    messages = [{"role": "user", "content": "hi"}]
    await _complete(llm, messages=messages, tools=[TOOL])
    [k] = sdk.calls
    assert k == {
        "model": "claude-opus-5-6",
        "max_tokens": 64000,
        "system": "s",
        "messages": messages,
        "tools": [{**TOOL, "eager_input_streaming": True}],
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "medium"},
        "betas": ["server-side-fallback-2026-07-01", "compact-2026-01-12"],
        "fallbacks": "default",
        "context_management": {"edits": [{"type": "compact_20260112"}]},
        "cache_control": {"type": "ephemeral"},
    }
    assert "eager_input_streaming" not in TOOL  # the caller's dict is left alone


async def test_effort_and_compaction_and_fallbacks_follow_the_settings(sdk):
    llm = AnthropicLLM(LLMConfig(compaction=False, fallbacks=None, effort="high"),
                       client=AsyncAnthropic(api_key="k"))
    await _complete(llm, effort="low")
    await _complete(llm)
    await llm.aclose()
    first, second = sdk.calls
    assert first["output_config"] == {"effort": "low"}
    assert second["output_config"] == {"effort": "high"}
    assert not {"context_management", "fallbacks", "tools"} & first.keys()


async def test_output_schema_sends_a_format_and_no_tools(sdk, llm):
    sdk.replies = [{"final": _message([{"type": "text", "text": '{"loop": "react"}'}])}]
    r = await _complete(llm, tools=[TOOL], output_schema=SCHEMA, effort="low")
    [k] = sdk.calls
    assert k["output_config"] == {
        "effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}}
    assert "tools" not in k and "tool_choice" not in k
    assert r["json"] == {"loop": "react"}


async def test_the_requests_of_an_agent_are_cached(sdk, llm):
    """The mark is the request's own field, so it follows the conversation as it grows."""
    await _complete(llm, tools=[TOOL])
    sdk.replies = [{}, {"final": _message([{"type": "text", "text": '{"loop": "react"}'}])}]
    await _complete(llm)  # these are made once: a judge's, the router's, a title's
    await _complete(llm, tools=[TOOL], output_schema=SCHEMA)
    agent, *others = sdk.calls
    assert agent["cache_control"] == {"type": "ephemeral"}
    assert not [k for k in others if "cache_control" in k]


async def test_the_clients_timeouts(monkeypatch):
    """Of the client AnthropicLLM makes for itself."""
    timeouts, real = [], AsyncAnthropic

    def silent(request):
        timeouts.append(request.extensions["timeout"])
        raise httpx2.ReadTimeout("silent", request=request)

    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda **kwargs: real(
        api_key="k", base_url="http://anthropic.test", **kwargs,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(silent))))
    llm = AnthropicLLM(L2Config().llm)
    with pytest.raises(LLMError):
        await _complete(llm)
    await llm.aclose()
    assert [(t["connect"], t["read"]) for t in timeouts] == [(10, 120)] * 3  # two retries


async def test_the_request_on_the_wire():
    """The real SDK over a transport that records: body, beta header and stream parsing."""
    seen = []
    events = [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
            "content": [], "stop_reason": None, "usage": {"input_tokens": 7, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {
            "type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": "hm"}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {
            "type": "tool_use", "id": "toolu_1", "name": "l3__search", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"q": "x"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"},
         "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def handle(request):
        seen.append(request)
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = AsyncAnthropic(
        api_key="k", base_url="http://anthropic.test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))
    llm = AnthropicLLM(L2Config().llm, client=client)
    deltas, on_delta = _collector()
    r = await _complete(llm, tools=[TOOL], on_delta=on_delta)
    await llm.aclose()

    [request] = seen
    sent = json.loads(request.content)
    assert request.headers["anthropic-beta"] == (
        "server-side-fallback-2026-07-01,compact-2026-01-12")
    assert sent["fallbacks"] == "default" and sent["stream"] is True
    assert sent["context_management"] == {"edits": [{"type": "compact_20260112"}]}
    assert sent["output_config"] == {"effort": "medium"}
    assert sent["cache_control"] == {"type": "ephemeral"}
    assert not {"tool_choice", "temperature", "top_p", "top_k"} & sent.keys()
    assert deltas == [("thinking", "hm")]
    assert r["content"] == [
        {"type": "thinking", "thinking": "hm", "signature": "sig"},
        {"type": "tool_use", "id": "toolu_1", "name": "l3__search", "input": {"q": "x"}}]
    assert r["stop_reason"] == "tool_use"
    assert r["usage"] == _used(7, 9)


def _used(input, output, *, read=0, created=0):
    return {"input_tokens": input, "output_tokens": output,
            "cache_read_input_tokens": read, "cache_creation_input_tokens": created}


# -- the response

async def test_deltas_content_and_compaction(sdk, llm):
    content = [
        {"type": "compaction", "content": "summary", "encrypted_content": "enc"},
        {"type": "thinking", "thinking": "t", "signature": "sig"},
        {"type": "text", "text": "ab"},
    ]
    sdk.replies = [{"final": _message(content), "events": [
        SimpleNamespace(type="thinking", thinking="t"),
        SimpleNamespace(type="message_start"),
        SimpleNamespace(type="text", text="a"),
        SimpleNamespace(type="text", text="b")]}]
    deltas, on_delta = _collector()
    r = await _complete(llm, on_delta=on_delta)
    assert deltas == [("thinking", "t"), ("text", "a"), ("text", "b")]
    assert r == {"content": content, "stop_reason": "end_turn", "compacted": True,
                 "usage": _used(7, 3), "context_tokens": 7,
                 "model": "claude-opus-5-6"}


async def test_not_compacted_without_a_compaction_block(sdk, llm):
    assert (await _complete(llm))["compacted"] is False


async def test_an_error_from_on_delta_is_the_callers(sdk, llm):
    sdk.replies = [{"events": [SimpleNamespace(type="text", text="a")]}]

    async def on_delta(kind, text):
        raise ValueError("mine")

    with pytest.raises(ValueError, match="mine"):
        await _complete(llm, on_delta=on_delta)
    assert len(sdk.calls) == 1


# -- stop reasons and failures (D4)

DISCARDED = {
    "stop_reason": {"final": _message(stop_reason="schema_enforcement_failed")},
    "tool json": {"error": ValueError("Unable to parse tool parameter JSON from model.")},
}


@pytest.mark.parametrize("bad", DISCARDED.values(), ids=DISCARDED.keys())
async def test_a_discarded_response_is_sent_again_twice_at_most(sdk, llm, bad):
    sdk.replies = [bad, bad]
    assert (await _complete(llm))["content"] == [{"type": "text", "text": "ok"}]
    assert len(sdk.calls) == 3
    sdk.calls.clear()
    sdk.replies = [bad, bad, bad, {}]
    with pytest.raises(LLMError):
        await _complete(llm)
    assert len(sdk.calls) == 3


async def test_json_that_does_not_parse_is_sent_again(sdk, llm):
    bad = {"final": _message([{"type": "text", "text": '{"loop": '}])}
    good = {"final": _message([{"type": "text", "text": '{"loop": "react"}'}])}
    sdk.replies = [bad, good]
    assert (await _complete(llm, output_schema=SCHEMA))["json"] == {"loop": "react"}
    sdk.replies = [bad, bad, bad]
    with pytest.raises(LLMError):
        await _complete(llm, output_schema=SCHEMA)


@pytest.mark.parametrize("details", [
    None, {"type": "refusal", "category": "cyber", "explanation": "no"}])
async def test_a_refusal_raises_with_its_details(sdk, llm, details):
    sdk.replies = [{"final": _message([], "refusal", stop_details=details)}]
    with pytest.raises(LLMRefusal) as caught:
        await _complete(llm, output_schema=SCHEMA)
    assert caught.value.stop_details == details
    assert len(sdk.calls) == 1


_REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages",
                          headers={"x-api-key": "sk-test-secret"})


def _status_error(message):
    body = {"type": "error", "error": {"type": "overloaded_error", "message": message}}
    return anthropic.APIStatusError(
        f"Error code: 529 - {body}", response=httpx2.Response(529, request=_REQUEST), body=body)


@pytest.mark.parametrize("error,says", [
    (_status_error("Overloaded"), "529"),
    (_status_error("bad key sk-test-secret"), "529"),
    (anthropic.APIConnectionError(request=_REQUEST), "APIConnectionError"),
    (httpx2.ReadError("Illegal header value b'sk-test-secret'"), "ReadError"),
    (TypeError("Could not resolve authentication method."), "ANTHROPIC_API_KEY"),
])
async def test_sdk_errors_become_llm_errors_without_secrets(sdk, llm, error, says):
    sdk.replies = [{"error": error}]
    with pytest.raises(LLMError) as caught:
        await _complete(llm)
    assert says in str(caught.value) and "sk-test-secret" not in str(caught.value)
    assert caught.value.__suppress_context__  # a traceback does not show the original either
    assert len(sdk.calls) == 1  # the SDK has done its own retries


FOREIGN = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a "
    "different conversation. Remove the block, or set `thinking.block_binding."
    "prefix_mismatch_behavior` to \"drop_block\". `tools` differs.")
BINDING_BETA = "thinking-binding-controls-2026-08-01"


def _refused(message, status=400):
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return {"error": make_status_error(
        f"Error code: {status}", body=body, response=httpx2.Response(status, request=_REQUEST))}


async def test_thinking_of_another_conversation_is_left_out_in_one_retry(sdk, llm):
    sdk.replies = [_refused(FOREIGN)]
    assert (await _complete(llm, tools=[TOOL]))["stop_reason"] == "end_turn"
    first, second = sdk.calls
    assert "block_binding" not in first["thinking"] and BINDING_BETA not in first["betas"]
    assert second == {**first, "betas": [*first["betas"], BINDING_BETA], "thinking": {
        **first["thinking"], "block_binding": {"prefix_mismatch_behavior": "drop_block"}}}
    await _complete(llm, tools=[TOOL])
    assert sdk.calls[2] == first  # the next request is a normal one again


async def test_the_retry_without_that_thinking_is_the_last(sdk, llm):
    sdk.replies = [_refused(FOREIGN), _refused(FOREIGN), {}]
    with pytest.raises(LLMError, match="400.*bound to a different conversation"):
        await _complete(llm)
    assert len(sdk.calls) == 2


async def test_a_response_discarded_after_that_retry_keeps_the_setting(sdk, llm):
    sdk.replies = [_refused(FOREIGN), DISCARDED["stop_reason"], {}]
    await _complete(llm)
    assert ["block_binding" in k["thinking"] for k in sdk.calls] == [False, True, True]


@pytest.mark.parametrize("message,status", [
    ("messages.1.content.0: Invalid `signature` in `thinking` block", 400),
    ("messages.1.content.0: `thinking` blocks cannot be modified", 400),
    ("max_tokens: too large", 400), (FOREIGN, 403), (FOREIGN, 500)])
async def test_no_other_refusal_is_tried_again(sdk, llm, message, status):
    sdk.replies = [_refused(message, status)]
    with pytest.raises(LLMError, match=str(status)):
        await _complete(llm)
    assert len(sdk.calls) == 1


# -- the real SDK over a mock transport

def _start(index, **block):
    return {"type": "content_block_start", "index": index, "content_block": block}


def _delta(index, type, **fields):
    return {"type": "content_block_delta", "index": index, "delta": {"type": type, **fields}}


def _stop(index):
    return {"type": "content_block_stop", "index": index}


def _sse(*blocks, stop_reason="end_turn"):
    """One response's events. Without a stop_reason the stream just ends, cut off."""
    events = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
        "content": [], "stop_reason": None, "usage": {"input_tokens": 7, "output_tokens": 1}}},
        *blocks]
    if stop_reason is not None:
        events += [{"type": "message_delta", "delta": {"stop_reason": stop_reason},
                    "usage": {"output_tokens": 9}}, {"type": "message_stop"}]
    return events


def _text(index, text):
    return [_start(index, type="text", text=""), _delta(index, "text_delta", text=text),
            _stop(index)]


def _tool_call(partial_json):
    return _sse(_start(0, type="tool_use", id="toolu_1", name="l3__search", input={}),
                *[_delta(0, "input_json_delta", partial_json=part) for part in partial_json],
                _stop(0), stop_reason="tool_use")


@pytest.fixture
async def wire():
    """An AnthropicLLM whose HTTP is wire.replies, one per request; wire.sent keeps bodies."""
    fake = SimpleNamespace(sent=[], replies=[])

    def handle(request):
        fake.sent.append(json.loads(request.content))
        body = "".join(
            f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in fake.replies.pop(0))
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    fake.llm = AnthropicLLM(L2Config().llm, client=AsyncAnthropic(
        api_key="k", base_url="http://anthropic.test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))))
    yield fake
    await fake.llm.aclose()


async def test_the_retry_without_foreign_thinking_on_the_wire():
    """A real 400, and the setting and its beta as the installed SDK sends them."""
    seen = []

    def handle(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx2.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": FOREIGN}})
        return httpx2.Response(200, text="".join(
            f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in _sse(*_text(0, "ok"))),
            headers={"content-type": "text/event-stream"})

    llm = AnthropicLLM(L2Config().llm, client=AsyncAnthropic(
        api_key="k", base_url="http://anthropic.test",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))))
    assert (await _complete(llm))["content"] == [{"type": "text", "text": "ok"}]
    await llm.aclose()
    first, second = [(BINDING_BETA in r.headers["anthropic-beta"].split(","),
                      json.loads(r.content)["thinking"]) for r in seen]
    plain = {"type": "adaptive", "display": "summarized"}
    assert first == (False, plain)
    assert second == (True, {**plain, "block_binding": {"prefix_mismatch_behavior": "drop_block"}})


async def test_a_fallback_block_goes_back_with_from(wire):
    models = {"from": {"model": "claude-opus-5-6"}, "to": {"model": "claude-opus-5-5"}}
    wire.replies = [
        _sse(_start(0, type="fallback", **models,
                    trigger={"type": "refusal", "category": "cyber"}), _stop(0),
             *_text(1, "ok")),
        _sse(*_text(0, "more")),
    ]
    history = [{"role": "user", "content": "hi"}]
    first = await _complete(wire.llm, messages=history)
    history += [{"role": "assistant", "content": first["content"]},
                {"role": "user", "content": "go on"}]
    await _complete(wire.llm, messages=history)
    for block in (first["content"][0], wire.sent[1]["messages"][1]["content"][0]):
        assert block["from"] == models["from"] and "from_" not in block


BAD_INPUT = {"cut off": ['{"path":"a",', '"content":"xx'], "trailing junk": ['{"a":1} junk']}


@pytest.mark.parametrize("parts", BAD_INPUT.values(), ids=BAD_INPUT.keys())
async def test_tool_input_that_is_not_json_is_not_repaired(wire, parts):
    wire.replies = [_tool_call(parts), _tool_call(['{"a"', ':1}'])]
    r = await _complete(wire.llm, tools=[TOOL])
    assert r["content"][0]["input"] == {"a": 1} and len(wire.sent) == 2
    wire.replies = [_tool_call(parts)] * 3
    with pytest.raises(LLMError, match="not JSON"):
        await _complete(wire.llm, tools=[TOOL])
    assert len(wire.sent) == 5


async def test_a_tool_call_without_input_is_fine(wire):
    wire.replies = [_tool_call([""])]
    assert (await _complete(wire.llm, tools=[TOOL]))["content"][0]["input"] == {}


async def test_a_stream_cut_off_before_its_stop_reason_is_an_error(wire):
    wire.replies = [_sse(_start(0, type="text", text=""),
                         _delta(0, "text_delta", text="half"), stop_reason=None)]
    with pytest.raises(LLMError, match="ended early"):
        await _complete(wire.llm)
    assert len(wire.sent) == 1


# -- tool input

def test_validate_tool_input():
    schema = {"type": "object", "required": ["q"], "properties": {"q": {"type": "string"}}}
    assert validate_tool_input(schema, {"q": "x"}) is None
    assert "'q' is a required property" in validate_tool_input(schema, {})
    assert validate_tool_input(schema, {"q": 1}).startswith("q: ")
    assert len(validate_tool_input(schema, {"q": ["x" * 10_000]})) <= 500


def test_validate_tool_input_is_draft_2020_12():
    schema = {"type": "object", "properties": {"p": {"prefixItems": [{"type": "integer"}]}}}
    assert validate_tool_input(schema, {"p": ["x"]}) is not None


def test_validate_tool_input_fetches_no_remote_schema():
    schema = {"$ref": "http://schema.invalid/s.json"}
    assert "invalid tool schema" in validate_tool_input(schema, {})


# -- FakeLLM

async def test_fake_llm_streams_and_records():
    deltas, on_delta = _collector()
    llm = FakeLLM([{"text": "你好世界"}])
    messages = [{"role": "user", "content": "hi"}]
    r = await llm.complete(system="s", messages=messages, tools=[TOOL], on_delta=on_delta,
                           effort="low")
    assert deltas == [("text", "你好"), ("text", "世界")]
    assert r["stop_reason"] == "end_turn" and r["compacted"] is False
    assert r["content"] == [{"type": "text", "text": "你好世界"}]
    messages[0]["content"] = "changed"
    assert llm.requests == [{
        "system": "s", "messages": [{"role": "user", "content": "hi"}], "tools": [TOOL],
        "effort": "low", "output_schema": None}]


async def test_fake_llm_turn_fields():
    deltas, on_delta = _collector()
    usage = {"input_tokens": 100, "output_tokens": 20}
    llm = FakeLLM([
        {"thinking": "hm", "tool_calls": [{"name": "a", "input": {"x": 1}},
                                          {"name": "b", "input": {}}], "usage": usage},
        {"json": {"loop": "react"}, "compacted": True},
    ])
    r = await llm.complete(system="", messages=[], tools=[], on_delta=on_delta)
    assert r["stop_reason"] == "tool_use" and r["usage"] == usage and "json" not in r
    assert [b["type"] for b in r["content"]] == ["thinking", "tool_use", "tool_use"]
    assert len({b["id"] for b in r["content"][1:]}) == 2
    assert r["content"][1]["input"] == {"x": 1} and deltas == [("thinking", "hm")]

    r = await llm.complete(system="", messages=[], tools=[], output_schema=SCHEMA)
    assert r["json"] == {"loop": "react"} and r["compacted"] is True
    assert [b["type"] for b in r["content"]] == ["compaction", "text"]
    assert json.loads(r["content"][1]["text"]) == {"loop": "react"}
    assert llm.requests[1]["output_schema"] == SCHEMA


async def test_fake_llm_fails_as_the_real_client_does():
    llm = FakeLLM([{"stop_reason": "refusal"}, {"stop_reason": "schema_enforcement_failed"}])
    with pytest.raises(LLMRefusal):
        await llm.complete(system="", messages=[], tools=[])
    with pytest.raises(LLMError):
        await llm.complete(system="", messages=[], tools=[])
    with pytest.raises(AssertionError):
        await llm.complete(system="", messages=[], tools=[])


# -- usage, discards and truncation

async def test_usage_includes_the_discarded_responses(sdk, llm):
    partial = _message([], stop_reason=None, usage={"input_tokens": 5, "output_tokens": 1})
    sdk.replies = [
        {"final": _message(stop_reason="schema_enforcement_failed")},
        {"error": ValueError("Unable to parse tool parameter JSON from model."),
         "snapshot": partial},
    ]
    assert (await _complete(llm))["usage"] == _used(19, 7)


async def test_usage_is_summed_over_the_iterations(sdk, llm):
    """Compaction and fallback hops are billed but not all in the top-level counts."""
    cache = {"cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    iterations = [
        {"type": "compaction", "input_tokens": 100, "output_tokens": 10, **cache},
        {"type": "message", "input_tokens": 20, "output_tokens": 2,
         "cache_creation_input_tokens": 30, "cache_read_input_tokens": 400},
        {"type": "fallback_message", "model": "claude-opus-5-5",
         "input_tokens": 7, "output_tokens": 3, **cache},
    ]
    sdk.replies = [{"final": _message(
        usage={"input_tokens": 7, "output_tokens": 3, "iterations": iterations})}]
    assert (await _complete(llm))["usage"] == _used(
        127, 15, read=400, created=30)


async def test_another_value_error_from_the_stream_is_not_resent(sdk, llm):
    sdk.replies = [{"error": ValueError("something else")}]
    with pytest.raises(LLMError, match="ValueError"):
        await _complete(llm)
    assert len(sdk.calls) == 1


async def test_a_failed_compaction_did_not_compact(sdk, llm):
    content = [{"type": "compaction", "content": None}, {"type": "text", "text": "ok"}]
    sdk.replies = [{"final": _message(content)}]
    r = await _complete(llm)
    assert r["compacted"] is False and r["content"][0]["type"] == "compaction"


@pytest.mark.parametrize("reason", ["max_tokens", "model_context_window_exceeded"])
async def test_truncated_structured_output_is_not_resent(sdk, llm, reason):
    sdk.replies = [{"final": _message([{"type": "text", "text": '{"loop": '}], reason)}]
    with pytest.raises(LLMError, match=rf"output truncated \({reason}\)"):
        await _complete(llm, output_schema=SCHEMA)
    assert len(sdk.calls) == 1


# -- the real SDK over a mock transport

_START = {"type": "message_start", "message": {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
    "content": [], "stop_reason": None, "usage": {"input_tokens": 7, "output_tokens": 1}}}


def _wired(events, seen):
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def handle(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    client = AsyncAnthropic(
        api_key="k", base_url="http://anthropic.test", max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))
    return AnthropicLLM(L2Config().llm, client=client)


async def test_text_and_compaction_stream_and_go_back_unchanged():
    events = [
        _START,
        {"type": "content_block_start", "index": 0, "content_block": {
            "type": "compaction", "content": None}},
        {"type": "content_block_delta", "index": 0, "delta": {
            "type": "compaction_delta", "content": "summary", "encrypted_content": "enc"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": "he"}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "text_delta", "text": "llo"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
         "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ]
    blocks = [{"type": "compaction", "content": "summary", "encrypted_content": "enc"},
              {"type": "text", "text": "hello"}]
    seen: list[dict] = []
    llm = _wired(events, seen)
    deltas, on_delta = _collector()
    history = [{"role": "user", "content": "hi"}]
    r = await _complete(llm, messages=history, on_delta=on_delta)
    assert deltas == [("text", "he"), ("text", "llo")]
    assert r["content"] == blocks and r["compacted"] is True

    history = [*history, {"role": "assistant", "content": r["content"]},
               {"role": "user", "content": "more"}]
    await _complete(llm, messages=history)
    await llm.aclose()
    assert seen[1]["messages"][1] == {"role": "assistant", "content": blocks}


async def test_an_error_event_in_the_stream_is_named_not_called_200():
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    llm = _wired([_START, error], [])
    with pytest.raises(LLMError) as caught:
        await _complete(llm)
    await llm.aclose()
    assert str(caught.value) == "Anthropic API error (overloaded_error): Overloaded"


# -- the size of the context

def _part(type, input, *, read=0, created=0, **extra):
    return {"type": type, "input_tokens": input, "output_tokens": 5,
            "cache_read_input_tokens": read, "cache_creation_input_tokens": created, **extra}


FALLBACK = {"model": "claude-opus-5-5"}


@pytest.mark.parametrize("parts, after, before", [
    # Compaction as the request came in: its own usage is no context size.
    ([_part("compaction", 900), _part("message", 20, read=300, created=4)], 324, None),
    # In the middle of a turn: the sampling before it had the context that was compacted.
    ([_part("message", 5, read=160_000), _part("compaction", 900), _part("message", 30)],
     30, 160_005),
    ([_part("message", 50), _part("message", 80)], 80, None),
    ([_part("message", 50), _part("fallback_message", 60, read=1, **FALLBACK)], 61, None),
    ([_part("message", 50), _part("advisor_message", 9000, **FALLBACK)], 50, None),
    ([_part("message", 50), _part("compaction", 9)], 50, 50),
])
async def test_the_context_size_is_that_of_the_last_sampling(sdk, llm, parts, after, before):
    sdk.replies = [{"final": _message(
        usage={"input_tokens": 1, "output_tokens": 1, "iterations": parts})}]
    r = await _complete(llm)
    assert (r["context_tokens"], r.get("context_tokens_before")) == (after, before)


async def test_the_context_size_without_iterations(sdk, llm):
    sdk.replies = [
        {"final": _message(stop_reason="schema_enforcement_failed")},  # not counted in it
        {"final": _message(usage={"input_tokens": 7, "output_tokens": 3,
                                  "cache_read_input_tokens": 100,
                                  "cache_creation_input_tokens": 10})}]
    r = await _complete(llm)
    assert r["context_tokens"] == 117 and "context_tokens_before" not in r
    assert r["usage"] == _used(14, 6, read=100, created=10)


async def test_fake_llm_context_size():
    usage = {"input_tokens": 9, "output_tokens": 1}
    llm = FakeLLM([{"usage": usage}, {"usage": usage, "context_tokens": 50,
                                      "context_tokens_before": 90}])
    first, second = [await llm.complete(system="", messages=[], tools=[]) for _ in range(2)]
    assert first["context_tokens"] == 9 and "context_tokens_before" not in first
    assert (second["context_tokens"], second["context_tokens_before"]) == (50, 90)


# -- credentials, as the installed SDK finds them

@pytest.fixture
def no_credentials(monkeypatch, tmp_path):
    for name in [n for n in os.environ if n.startswith("ANTHROPIC_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")  # nothing goes further


async def _why(llm) -> str:
    with pytest.raises(LLMError) as caught:
        await _complete(llm)
    return str(caught.value)


async def test_credentials_that_come_later_are_found(no_credentials, monkeypatch):
    """Without them there is an LLM all the same, whose calls say what to do."""
    llm = AnthropicLLM(L2Config().llm)
    assert "ant auth login" in await _why(llm) and "ANTHROPIC_API_KEY" in await _why(llm)
    monkeypatch.setenv("ANTHROPIC_PROFILE", "gone")
    assert "credentials cannot be loaded" in await _why(llm)
    monkeypatch.delenv("ANTHROPIC_PROFILE")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    monkeypatch.setattr(anthropic, "DEFAULT_MAX_RETRIES", 0)
    assert "APIConnectionError" in await _why(llm)  # it got as far as sending
    await llm.aclose()


async def test_a_profile_is_enough(no_credentials, monkeypatch, tmp_path):
    """As `ant auth login` leaves one."""
    folder = tmp_path / ".config" / "anthropic"
    (folder / "configs").mkdir(parents=True)
    (folder / "credentials").mkdir()
    (folder / "configs" / "default.json").write_text(json.dumps(
        {"version": "1.0", "authentication": {"type": "user_oauth"}}))
    secret = folder / "credentials" / "default.json"
    secret.write_text(json.dumps({"version": "1.0", "type": "oauth_token",
                                  "access_token": "sk-test-secret"}))
    for path in (folder.parent, folder, folder / "configs", folder / "credentials"):
        path.chmod(0o700)
    secret.chmod(0o600)
    seen = []

    def handle(request):
        seen.append(request.headers.get("authorization"))
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
                       for e in _sse(*_text(0, "ok")))
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    real = AsyncAnthropic
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda **kwargs: real(
        **kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))))
    llm = AnthropicLLM(L2Config().llm)
    assert (await _complete(llm))["content"][0]["text"] == "ok"
    assert seen == ["Bearer sk-test-secret"]
    await llm.aclose()


async def test_an_expired_login_says_so_without_quoting_the_answer(sdk, llm):
    sdk.replies = [{"error": WorkloadIdentityError("refused: sk-test-secret", status_code=400)}]
    said = await _why(llm)
    assert "ant auth login" in said and "secret" not in said
