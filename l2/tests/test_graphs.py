"""The built-in graphs: rounds of an answer and its check, their arguments, /loops, and every
request landing at each of their nodes."""

import asyncio
import contextlib
import copy
import json
import random

import pytest

from agentloop.config import L2Config
from agentloop.llm.client import LLMResponse, Usage
from agentloop.loop.state import OUTCOME_UNKNOWN, UNEXECUTED
from agentloop.mcp.state_store import InMemoryStateStore
from agentloop.mcp.tool_gateway import ToolGateway
from agentloop.models import ApiError, CreateRun, EditIn, ResumeIn
from agentloop.web.app import Services
from conftest import (
    all_events, assert_valid_history, start_run, wait_event, wait_run_events, wait_status,
    wait_until)

pytestmark = pytest.mark.usefixtures("valid_requests")

REFLEXION, OPTIMIZER = "graph:reflexion", "graph:evaluator_optimizer"
ARGS = {REFLEXION: {"success_criteria": "要正確"}, OPTIMIZER: {"rubric": ["正確", "簡短"]}}
both = pytest.mark.parametrize("graph", [REFLEXION, OPTIMIZER])

SEARCH = {"name": "l3__search", "input": {"query": "x"}}
EDIT = {"name": "l3__code_edit",
        "input": {"uri": "code://r/a.py#f", "op": "replace", "new_code": "new", "dry_run": False}}


# -- the brief's

async def test_loops_listing(client):
    loops = {l["name"]: l for l in (await client.get("/loops")).json()}
    assert {"react", "plan_execute", "graph:reflexion", "graph:evaluator_optimizer"} <= set(loops)
    assert loops["graph:evaluator_optimizer"]["args_defaults"] == {"threshold": 8.0, "max_rounds": 3}
    assert "rubric" in loops["graph:evaluator_optimizer"]["args_schema"]["required"]

async def test_graph_args_invalid_422(client):
    sid = (await client.post("/sessions")).json()["session_id"]
    r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "graph:evaluator_optimizer", "graph_args": {"threshold": "high"}})
    assert r.status_code == 422

async def test_evaluator_optimizer_rounds(client, fake_llm):
    fake_llm.load([{"text": "v1"}, {"json": {"scores": {"c1": 5}, "total": 5, "critique": "不夠"}},
                   {"text": "v2"}, {"json": {"scores": {"c1": 9}, "total": 9, "critique": "好"}}, {"text": "t"}])
    sid, rid = await start_run(client, "寫一段", loop="graph:evaluator_optimizer", graph_args={"rubric": ["正確"]})
    events = await wait_run_events(client, rid, until="run.result")
    assert [e["data"]["total"] for e in events if e["type"] == "evaluation"] == [5, 9] and events[-1]["data"]["text"] == "v2"

async def test_reflexion_stops_at_max_rounds(client, fake_llm):
    fake_llm.load([{"text": "a"}, {"json": {"passed": False, "critique": "x"}}, {"text": "b"}, {"json": {"passed": False, "critique": "y"}}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="graph:reflexion", graph_args={"success_criteria": "含 c", "max_rounds": 2})
    events = await wait_run_events(client, rid, until="run.result")
    assert len([e for e in events if e["type"] == "evaluation"]) == 2 and events[-1]["data"]["text"] == "b"


# -- helpers

def _verdict(graph, passed, critique="意見"):
    if graph == REFLEXION:
        return {"passed": passed, "critique": critique}
    score = 9 if passed else 5
    return {"scores": {"c1": score, "c2": score}, "total": score, "critique": critique}


async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


async def _of(client, rid, type):
    return [e["data"] for e in await all_events(client, rid) if e["type"] == type]


async def _rounds(client, rid):
    return [e["round"] for e in await _of(client, rid, "evaluation")]


async def _record(client, rid):
    return (await client.get(f"/runs/{rid}")).json()["run"]


def _asks_for(request):
    """What a request is: "check", "router" or "answer"."""
    properties = (request["output_schema"] or {}).get("properties") or {}
    return "router" if "loop" in properties else "check" if properties else "answer"


def _text(message):
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if b["type"] == "text")


def _all_text(request):
    return "\n".join(_text(m) for m in request["messages"])


def _results(message):
    return [b["content"] for b in message["content"] if b["type"] == "tool_result"]


def _fast(services):
    committer = services.runs.committer
    committer._retry_delays, committer._probe_seconds = (.001,), .01


class RoundsLLM:
    """Looks something up and then answers 第 n 稿, n counting the answers in the conversation;
    the first fails its check. It answers from what it is sent alone, so that a call made again
    gets the same answer. `during` is awaited in the call of that number."""

    def __init__(self):
        self.requests: list[dict] = []
        self.during: dict = {}
        self.delay = None
        self._calls = 0

    async def complete(self, *, system, messages, tools, on_delta=None, effort=None,
                       output_schema=None):
        assert_valid_history(messages)
        request = copy.deepcopy({"messages": messages, "tools": tools,
                                 "output_schema": output_schema})
        self.requests.append(request)
        if self.delay is not None:
            await self.delay()
        if (hook := self.during.pop(len(self.requests), None)) is not None:
            await hook()
        response = LLMResponse(content=[], stop_reason="end_turn", compacted=False,
                               context_tokens=1, model="x",
                               usage=Usage(input_tokens=1, output_tokens=1))
        kind = _asks_for(request)
        if kind == "router":
            response["json"] = {"loop": "react", "reason": "簡單"}
        elif kind == "check":
            passed = "第1稿" not in _all_text(request)
            graph = REFLEXION if "passed" in output_schema["properties"] else OPTIMIZER
            response["json"] = _verdict(graph, passed)
        else:
            answers = [i for i, m in enumerate(messages) if m["role"] == "assistant" and _text(m)]
            since = messages[answers[-1] + 1:] if answers else messages
            if any(b["type"] == "tool_result" and not b["is_error"] for m in since
                   if m["role"] == "user" and isinstance(m["content"], list)
                   for b in m["content"]):
                response["content"] = [
                    {"type": "thinking", "thinking": "嗯", "signature": "s"},
                    {"type": "text", "text": f"第{len(answers) + 1}稿"}]
            else:
                self._calls += 1
                response["stop_reason"] = "tool_use"
                response["content"] = [{"type": "tool_use", "id": f"tu{self._calls}", **SEARCH}]
        return response

    @property
    def asked(self):
        return [_asks_for(r) for r in self.requests]


# What a run of RoundsLLM asks for, undisturbed. With the tools nodes these are 8 steps.
KINDS = ["answer", "answer", "check"] * 2


@pytest.fixture
def rounds_llm():
    return RoundsLLM()


@pytest.fixture(autouse=True)
def no_titles(monkeypatch):
    """A title's LLM call would be among the requests."""
    monkeypatch.setattr("agentloop.sessions.SessionService.start_auto_title",
                        lambda *args: None)


@contextlib.asynccontextmanager
async def _bare(cfg, store, llm, client_for):
    services = Services.assemble(cfg, store=store, tools=ToolGateway({}), llm=llm)
    try:
        yield client_for(services)
    finally:
        await services.shutdown()


@pytest.fixture
async def bare_client(cfg, store, app_llm, client_for):
    """client without an MCP server, which takes most of a short test's time."""
    async with _bare(cfg, store, app_llm, client_for) as client:
        yield client


async def _start(client, graph, prompt="原始要求", limits=None, **args):
    _, rid = await start_run(client, prompt, loop=graph, limits=limits,
                             graph_args={**ARGS[graph], **args})
    return rid


# -- the rounds

@both
async def test_a_round_goes_on_with_the_same_conversation(client, rounds_llm, graph):
    rid = await _start(client, graph)
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "第2稿" and rounds_llm.asked == KINDS
    assert run["usage"]["steps"] == 8 and run["usage"]["tokens"] == 12
    before, after = rounds_llm.requests[1]["messages"], rounds_llm.requests[3]["messages"]
    assert after[:len(before)] == before  # nothing is rewritten, thinking neither
    answer, critique = after[len(before):]
    assert [b["type"] for b in answer["content"]] == ["thinking", "text"]
    assert critique["role"] == "user" and "意見" in _text(critique)
    assert await _rounds(client, rid) == [1, 2]


@both
async def test_what_the_check_is_sent(client, rounds_llm, graph):
    rid = await _start(client, graph)
    await wait_status(client, rid, "completed")
    first, second = (r for r in rounds_llm.requests if _asks_for(r) == "check")
    for n, request in ((1, first), (2, second)):
        assert request["tools"] == [] and len(request["messages"]) == 1
        said = _all_text(request)
        assert "原始要求" in said and "正確" in said and f"第{n}稿" in said
        assert request["output_schema"]["additionalProperties"] is False
        # The API refuses a schema with these.
        assert not {"minimum", "maximum", "minItems"} & set(
            json.dumps(request["output_schema"]).replace('"', " ").split())
    assert "第1稿" not in _all_text(second)
    if graph == OPTIMIZER:
        scores = first["output_schema"]["properties"]["scores"]
        assert list(scores["properties"]) == scores["required"] == ["c1", "c2"]
        assert [p["description"] for p in scores["properties"].values()] == ["正確", "簡短"]
        assert "c1. 正確\nc2. 簡短" in _all_text(first)
        feedback = _text(rounds_llm.requests[3]["messages"][-1])
        assert "正確：5" in feedback and "c1" not in feedback


async def test_the_evaluation_of_reflexion(client, rounds_llm):
    rid = await _start(client, REFLEXION)
    await wait_status(client, rid, "completed")
    assert await _of(client, rid, "evaluation") == [
        {"criteria": "要正確", "round": n, "passed": n == 2, "critique": "意見"} for n in (1, 2)]


async def test_the_evaluation_of_the_optimizer(client, rounds_llm):
    rid = await _start(client, OPTIMIZER)
    await wait_status(client, rid, "completed")
    assert await _of(client, rid, "evaluation") == [
        {"rubric": ["正確", "簡短"], "round": n, "scores": {"正確": s, "簡短": s}, "total": s,
         "critique": "意見"} for n, s in ((1, 5), (2, 9))]


@both
async def test_passing_at_once(bare_client, fake_llm, graph):
    fake_llm.load([{"text": "a"}, {"json": _verdict(graph, True, "")}])
    rid = await _start(bare_client, graph)
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "a"
    assert await _rounds(bare_client, rid) == [1]


@both
async def test_one_round_is_one_answer(bare_client, fake_llm, graph):
    fake_llm.load([{"text": "a"}, {"json": _verdict(graph, False)}])
    rid = await _start(bare_client, graph, max_rounds=1)
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "a"


@pytest.mark.parametrize("total, threshold, passes", [
    (8, 8, True), (7.9, 8, False), (0, 0, True), (9.5, 10, False), (10, 10, True)])
async def test_the_total_is_the_models_and_reaching_the_threshold_is_enough(
        bare_client, fake_llm, total, threshold, passes):
    verdict = {"scores": {"c1": 1, "c2": 1}, "total": total, "critique": "c"}
    fake_llm.load([{"text": "a"}, {"json": verdict}, {"text": "b"},
                   {"json": _verdict(OPTIMIZER, True) | {"total": 10}}])
    rid = await _start(bare_client, OPTIMIZER, threshold=threshold)
    assert (await wait_status(bare_client, rid, "completed"))["result"] == ("a" if passes else "b")


@both
async def test_an_empty_answer_and_an_empty_critique(bare_client, fake_llm, graph):
    """Neither may leave an empty text or two user messages in a row."""
    fake_llm.load([{}, {"json": _verdict(graph, False, "")}, {"text": "b"},
                   {"json": _verdict(graph, True)}])
    rid = await _start(bare_client, graph)
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "b"
    [message] = fake_llm.requests[2]["messages"]
    assert all(b["text"].strip() for b in message["content"])


# -- the check's answer is checked

BAD = {
    REFLEXION: [{}, {"passed": True}, {"critique": "x"}, {"passed": "yes", "critique": "x"}, [],
                None, {"passed": True, "critique": "x", "more": 1}],
    OPTIMIZER: [
        {}, None, {**_verdict(OPTIMIZER, True), "scores": {"c1": 9}},
        {**_verdict(OPTIMIZER, True), "scores": {}},
        {**_verdict(OPTIMIZER, True), "scores": {"c1": 9, "c2": 9, "c3": 9}},
        {**_verdict(OPTIMIZER, True), "scores": {"正確": 9, "簡短": 9}},
        *[{**_verdict(OPTIMIZER, True), "scores": {"c1": 9, "c2": bad}}
          for bad in (float("nan"), float("inf"), -1, 10.5, "9", True, None, 10**400)],
        *[{**_verdict(OPTIMIZER, True), "total": bad}
          for bad in (float("nan"), float("-inf"), 18, -1, "9", None)]],
}
bad_verdicts = pytest.mark.parametrize(
    "graph, bad", [(graph, bad) for graph, answers in BAD.items() for bad in answers],
    ids=lambda value: value if isinstance(value, str) else repr(value)[:60])


@bad_verdicts
async def test_a_bad_verdict_is_asked_for_again(bare_client, fake_llm, graph, bad):
    fake_llm.load([{"text": "a"}, {"json": bad}, {"json": _verdict(graph, True)}])
    rid = await _start(bare_client, graph)
    run = await wait_status(bare_client, rid, "completed")
    assert run["result"] == "a" and run["usage"]["tokens"] == 6  # the bad one was paid for
    assert await _rounds(bare_client, rid) == [1]


@both
async def test_a_verdict_bad_every_time_pauses_the_run(bare_client, fake_llm, graph):
    fake_llm.load([{"text": "a"}, *[{"json": BAD[graph][2]}] * 3])
    rid = await _start(bare_client, graph)
    run = await wait_status(bare_client, rid, "paused", reason="llm_error")
    assert run["detail"] and run["usage"]["tokens"] == 8 and run["usage"]["steps"] == 1
    assert await _rounds(bare_client, rid) == []
    fake_llm.load([{"json": _verdict(graph, True)}])
    await _post(bare_client, rid, "resume")
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "a"


@pytest.mark.parametrize("failure", ["refusal", "schema_enforcement_failed", "max_tokens"])
@pytest.mark.parametrize("at", range(5))
@both
async def test_an_llm_failure_at_any_node_can_be_resumed(client, fake_llm, graph, failure, at):
    script = [{"tool_calls": [SEARCH]}, {"text": "a"}, {"json": _verdict(graph, False)},
              {"text": "b"}, {"json": _verdict(graph, True)}]
    fake_llm.load([*script[:at], {"stop_reason": failure}])
    rid = await _start(client, graph)
    run = await wait_status(client, rid, "paused", reason="llm_error")
    assert (run["detail"] == "refusal") == (failure == "refusal")
    assert ("output truncated (max_tokens)" == run["detail"]) == (failure == "max_tokens")
    fake_llm.load(script[at:])
    await _post(client, rid, "resume")
    assert (await wait_status(client, rid, "completed"))["result"] == "b"
    assert len(fake_llm.requests) == 6
    assert fake_llm.requests[at] == fake_llm.requests[at + 1]
    assert await _rounds(client, rid) == [1, 2]


# -- limits

@both
async def test_the_step_limit_is_checked_before_every_llm_node(client, rounds_llm, graph):
    rid = await _start(client, graph, limits={"steps": 1})
    pauses = 0
    while (run := await wait_until(lambda: _record(client, rid), lambda r: r["status"] in (
            "paused", "completed", "failed")))["status"] != "completed":
        assert run["pause_reason"] == "limit_steps"
        pauses += 1
        await _post(client, rid, "resume", limits={"steps": run["usage"]["steps"] + 1})
    assert rounds_llm.asked == KINDS and pauses == 5
    assert run["result"] == "第2稿" and await _rounds(client, rid) == [1, 2]


@both
async def test_checks_count_toward_the_token_limit(bare_client, fake_llm, graph):
    spent = {"usage": {"input_tokens": 40, "output_tokens": 10}}
    fake_llm.load([{"text": "a", **spent}, {"json": _verdict(graph, False), **spent}])
    rid = await _start(bare_client, graph, limits={"tokens": 100})
    run = await wait_status(bare_client, rid, "paused", reason="limit_tokens")  # before round 2
    assert run["usage"]["tokens"] == 100 and await _rounds(bare_client, rid) == [1]
    fake_llm.load([{"text": "b", **spent}, {"json": _verdict(graph, True), **spent}])
    await _post(bare_client, rid, "resume", limits={"tokens": 150})
    await wait_status(bare_client, rid, "paused", reason="limit_tokens")  # before the second check
    await _post(bare_client, rid, "resume", limits={"tokens": 1000})
    assert (await wait_status(bare_client, rid, "completed"))["usage"]["tokens"] == 200


@both
async def test_a_limit_between_two_tries_at_a_verdict(bare_client, fake_llm, graph):
    fake_llm.load([{"text": "a"}, {"json": {}}])
    rid = await _start(bare_client, graph, limits={"tokens": 4})
    await wait_status(bare_client, rid, "paused", reason="limit_tokens")
    assert len(fake_llm.requests) == 2 and await _rounds(bare_client, rid) == []


# -- stop, crash, outage and edit during each LLM call

@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("at", range(1, 7))
@both
async def test_a_stop_at_any_node(client, rounds_llm, fake_mcp, restart, graph, at, restarts):
    rounds_llm.during[at] = lambda: _post(client, rid, "stop")
    rid = await _start(client, graph)
    await wait_status(client, rid, "paused", reason="user_stop")
    assert len(rounds_llm.requests) == at
    resumed = await restart(client) if restarts else client
    await _post(resumed, rid, "resume")
    run = await wait_status(resumed, rid, "completed")
    assert run["result"] == "第2稿" and rounds_llm.asked == KINDS  # nothing was asked twice
    assert len(fake_mcp.calls("search")) == 2 and run["usage"]["steps"] == 8
    assert await _rounds(resumed, rid) == [1, 2]


@pytest.mark.parametrize("at", range(1, 7))
@both
async def test_a_crash_at_any_node(client, rounds_llm, fake_mcp, restart, graph, at):
    reached = asyncio.Event()

    async def hang():
        reached.set()
        await asyncio.Event().wait()

    rounds_llm.during[at] = hang
    rid = await _start(client, graph)
    async with asyncio.timeout(5):
        await reached.wait()
    client = await restart(client)
    await wait_status(client, rid, "paused", reason="server_restart")
    await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    # Only the call that was cut off is made again.
    assert rounds_llm.asked == [*KINDS[:at], *KINDS[at - 1:]]
    assert rounds_llm.requests[at - 1] == rounds_llm.requests[at]
    assert run["result"] == "第2稿" and len(fake_mcp.calls("search")) == 2
    assert run["usage"]["steps"] == 8 and await _rounds(client, rid) == [1, 2]


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("at", range(1, 7))
@both
async def test_an_outage_at_any_node(
        client, rounds_llm, store, restart, fake_mcp, graph, at, restarts):
    """The step's commit is kept and sent later, or lost with the process, and made again."""
    _fast(client.services)

    async def down():
        store.fail_commits = True

    rounds_llm.during[at] = down
    rid = await _start(client, graph)
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    if restarts:
        await client.services.shutdown()
        store.fail_commits = False
        client = await restart(client)
    else:
        store.fail_commits = False
    await wait_until(lambda: store.run_get(rid), lambda r: r["status"] == "paused")
    await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    assert rounds_llm.asked == ([*KINDS[:at], *KINDS[at - 1:]] if restarts else KINDS)
    assert run["result"] == "第2稿" and run["usage"]["steps"] == 8
    assert len(fake_mcp.calls("search")) == 2
    assert await _rounds(client, rid) == [1, 2]


@pytest.mark.parametrize("how", ["edit", "resume", "crash"])
@pytest.mark.parametrize("at", range(1, 7))
@both
async def test_an_edit_at_any_node(client, rounds_llm, restart, graph, at, how):
    """It joins the conversation, which goes on: also after an answer, checked or not. how: by
    /edit, with the resume after a stop, or by /edit and a restart before it is applied."""
    edited = asyncio.Event()

    async def edit():
        await _post(client, rid, "edit", prompt="改成丙")
        if how == "crash":
            edited.set()
            await asyncio.Event().wait()

    rounds_llm.during[at] = (lambda: _post(client, rid, "stop")) if how == "resume" else edit
    rid = await _start(client, graph)
    if how == "resume":
        await wait_status(client, rid, "paused", reason="user_stop")
        await _post(client, rid, "resume", edit_prompt="改成丙")
    elif how == "crash":
        async with asyncio.timeout(5):
            await edited.wait()
        client = await restart(client)
        await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    requests = rounds_llm.requests
    assert all("改成丙" not in _all_text(r) for r in requests[:at])
    assert _asks_for(requests[at]) == "answer"
    last = requests[at]["messages"][-1]
    assert _text(last).endswith("改成丙")
    if at in (1, 4) and how != "crash":  # its call was not run
        assert _results(last) == [UNEXECUTED]
    if at == 3 and how != "crash":  # behind the critique, in the same message
        assert "意見" in _text(last)
    # Everything after knows of it, once, the checks too.
    assert all(_all_text(r).count("改成丙") == 1 for r in requests[at:])
    assert _asks_for(requests[-1]) == "check" and run["edits_applied"] == 1
    # After a check that had ended the run, the rounds are counted anew.
    assert await _rounds(client, rid) == {
        ("edit", 6): [1, 2, 1], ("resume", 6): [1, 2, 1],
        **{(h, a): [1] for h in ("edit", "resume") for a in (2,)},
        ("crash", 3): [1]}.get((how, at), [1, 2])


@both
async def test_an_edit_after_the_last_round_gets_rounds_of_its_own(bare_client, gated_llm, graph):
    rid = await _start(bare_client, graph, max_rounds=2)
    for n in (1, 2):
        gated_llm.release(f"v{n}")
        if n == 1:
            gated_llm.release_turn({"json": _verdict(graph, False)})
    await gated_llm.wait_called(4)
    await _post(bare_client, rid, "edit", prompt="再短一點")
    gated_llm.release_turn({"json": _verdict(graph, False)})  # it would have ended the run
    for n in (3, 4):
        gated_llm.release(f"v{n}")
        gated_llm.release_turn({"json": _verdict(graph, False)})
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "v4"
    assert await _rounds(bare_client, rid) == [1, 2, 1, 2]
    assert len(await _of(bare_client, rid, "run.result")) == 1


@both
async def test_an_edit_in_a_round_does_not_count_the_rounds_anew(bare_client, gated_llm, graph):
    rid = await _start(bare_client, graph, max_rounds=2)
    gated_llm.release("v1")
    gated_llm.release_turn({"json": _verdict(graph, False)})
    await gated_llm.wait_called(3)
    await _post(bare_client, rid, "edit", prompt="再短一點")
    gated_llm.release("v2")
    gated_llm.release("v3")
    gated_llm.release_turn({"json": _verdict(graph, False)})
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "v3"
    assert await _rounds(bare_client, rid) == [1, 2]


@both
async def test_an_edit_at_a_limit_before_the_check(client, rounds_llm, graph):
    rid = await _start(client, graph, limits={"steps": 3})
    await wait_status(client, rid, "paused", reason="limit_steps")
    await _post(client, rid, "resume", edit_prompt="甲句", limits={"steps": 50})
    await wait_status(client, rid, "completed")
    assert rounds_llm.asked == ["answer"] * 4 + ["check"]
    assert "第1稿" in _all_text(rounds_llm.requests[2])


# -- approvals in a round

async def _asked(client, rid, total):
    await wait_event(client, rid, "approval.requested", nth=total)
    await wait_status(client, rid, "awaiting_approval")
    return (await _of(client, rid, "approval.requested"))[-1]


async def _approve(client, rid, asked, expect=200, decision="approve"):
    r = await client.post(f"/runs/{rid}/approvals/{asked['approval_id']}",
                          json={"decision": decision})
    assert r.status_code == expect, r.text


def _made(fake_mcp):
    return len(fake_mcp.calls("code_edit", dry_run=False))


@both
async def test_the_same_edit_is_approved_anew_in_each_round(client, fake_llm, fake_mcp, graph):
    call = {**EDIT, "id": "same"}
    fake_llm.load([{"tool_calls": [call]}, {"text": "a"}, {"json": _verdict(graph, False)},
                   {"tool_calls": [call]}, {"text": "b"}, {"json": _verdict(graph, True)}])
    rid = await _start(client, graph)
    first = await _asked(client, rid, 1)
    assert first["preview"]["diff"] and _made(fake_mcp) == 0
    await _approve(client, rid, first)
    second = await _asked(client, rid, 2)
    assert second["approval_id"] != first["approval_id"] and _made(fake_mcp) == 1
    await _approve(client, rid, first, 409)
    await _approve(client, rid, second, decision="reject")
    assert (await wait_status(client, rid, "completed"))["result"] == "b"
    assert _made(fake_mcp) == 1


@pytest.mark.parametrize("how", ["stop", "restart"])
@pytest.mark.parametrize("round", [1, 2])
@both
async def test_an_approval_does_not_outlive_a_pause(
        client, fake_llm, fake_mcp, restart, graph, round, how):
    fake_llm.load([
        *([{"text": "a"}, {"json": _verdict(graph, False)}] if round == 2 else []),
        {"tool_calls": [EDIT]}, {"text": "b"}, {"json": _verdict(graph, True)}])
    rid = await _start(client, graph)
    first = await _asked(client, rid, 1)
    if how == "stop":
        await _post(client, rid, "stop")
    else:
        client = await restart(client)
    await _approve(client, rid, first, 409)
    await _post(client, rid, "resume")
    second = await _asked(client, rid, 2)
    assert second["approval_id"] != first["approval_id"] and _made(fake_mcp) == 0
    await _approve(client, rid, second)
    await wait_status(client, rid, "completed")
    assert _made(fake_mcp) == 1 and await _rounds(client, rid) == list(range(1, round + 1))


@both
async def test_an_edit_while_awaiting_approval(client, fake_llm, fake_mcp, graph):
    fake_llm.load([{"tool_calls": [EDIT]}, {"text": "b"}, {"json": _verdict(graph, True)}])
    rid = await _start(client, graph)
    asked = await _asked(client, rid, 1)
    await _post(client, rid, "edit", prompt="別改")
    await wait_status(client, rid, "completed")
    await _approve(client, rid, asked, 409)
    assert _made(fake_mcp) == 0
    assert _results(fake_llm.requests[1]["messages"][-1]) == [UNEXECUTED]
    assert "別改" in _all_text(fake_llm.requests[2])


@both
async def test_a_crash_in_the_tools_and_an_edit(client, fake_llm, gateway, restart, graph,
                                                monkeypatch):
    """The graph's thread gets what react's does: the call may have run."""
    fake_llm.load([{"tool_calls": [SEARCH]}, {"text": "b"}, {"json": _verdict(graph, True)}])
    reached, call = asyncio.Event(), gateway.call

    async def hang(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(gateway, "call", hang)
    rid = await _start(client, graph)
    async with asyncio.timeout(5):
        await reached.wait()
    monkeypatch.setattr(gateway, "call", call)
    client = await restart(client)
    await _post(client, rid, "resume", edit_prompt="更多")
    await wait_status(client, rid, "completed")
    assert _results(fake_llm.requests[1]["messages"][-1]) == [OUTCOME_UNKNOWN]


# -- sub-agents

@both
async def test_a_round_can_start_a_sub_agent(client, fake_llm, graph):
    spawn = {"name": "l2__spawn_subagent", "input": {"task": "查 A"}}
    fake_llm.load([{"tool_calls": [spawn]}, {"tool_calls": [EDIT]}, {"text": "A=1"},
                   {"text": "b"}, {"json": _verdict(graph, True)}])
    rid = await _start(client, graph)
    assert (await wait_status(client, rid, "completed"))["result"] == "b"
    [child] = (await client.get(f"/runs/{rid}")).json()["children"]
    assert (child["loop"], child["result"]) == ("react", "A=1")
    assert await _of(client, rid, "approval.requested") == []  # the child's edit is refused
    assert "NOT_FOUND" in _results(fake_llm.requests[2]["messages"][-1])[0]


@both
async def test_a_sub_agent_cannot_be_a_graph(client, fake_llm, graph):
    spawn = {"name": "l2__spawn_subagent", "input": {"task": "查 A", "loop": graph}}
    fake_llm.load([{"tool_calls": [spawn]}, {"text": "b"}])
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")
    assert (await client.get(f"/runs/{rid}")).json()["children"] == []
    assert "INVALID_ARGUMENT" in _results(fake_llm.requests[1]["messages"][-1])[0]


# -- /loops and graph_args

async def test_every_loop_is_described(bare_client):
    loops = (await bare_client.get("/loops")).json()
    assert [l["name"] for l in loops] == ["react", "plan_execute", REFLEXION, OPTIMIZER]
    for loop in loops:
        graph = loop["name"].startswith("graph:")
        assert loop["kind"] == ("graph" if graph else "loop") and loop["description"]
        assert ("args_schema" in loop) == ("args_defaults" in loop) == graph
    reflexion = loops[2]
    assert reflexion["args_defaults"] == {"max_rounds": 3}
    assert reflexion["args_schema"]["required"] == ["success_criteria"]
    assert reflexion["args_schema"]["additionalProperties"] is False
    assert reflexion["args_schema"]["properties"]["max_rounds"] | {"minimum": 1, "maximum": 10} \
        == reflexion["args_schema"]["properties"]["max_rounds"]


async def _create(client, body):
    sid = (await client.post("/sessions")).json()["session_id"]
    return await client.post(f"/sessions/{sid}/runs", content=json.dumps({"prompt": "q", **body}),
                             headers={"content-type": "application/json"})


@pytest.mark.parametrize("graph, args, field", [
    (REFLEXION, None, "success_criteria"), (REFLEXION, {}, "success_criteria"),
    *[(REFLEXION, {"success_criteria": bad}, "success_criteria") for bad in ("", "  ", 1, None, "x" * 2001)],
    *[(REFLEXION, {"success_criteria": "x", "max_rounds": bad}, "max_rounds")
      for bad in (0, 11, -1, 1.5, "many", "3", True, None, float("nan"))],
    (REFLEXION, {"success_criteria": "x", "rubric": ["y"]}, "rubric"),
    (OPTIMIZER, None, "rubric"),
    *[(OPTIMIZER, {"rubric": bad}, "rubric")
      for bad in ([], "x", ["x"] * 21, ["x", ""], [" "], [1], ["x" * 2001], None)],
    *[(OPTIMIZER, {"rubric": ["x"], "threshold": bad}, "threshold")
      for bad in (-0.1, 10.1, "high", "8", True, None, float("nan"), float("inf"))],
    *[(OPTIMIZER, {"rubric": ["x"], "max_rounds": bad}, "max_rounds") for bad in (0, 11, True, "3")],
    (OPTIMIZER, {"rubric": ["x"], "max_round": 1}, "max_round"),
])
async def test_bad_graph_args_are_refused(bare_client, store, graph, args, field):
    r = await _create(bare_client, {"loop": graph, "graph_args": args})
    assert r.status_code == 422
    found = [error["loc"] for error in r.json()["detail"]]
    assert all(loc[:2] == ["body", "graph_args"] for loc in found)
    assert field in {loc[2] for loc in found}
    assert await store.run_list() == []


@pytest.mark.parametrize("loop", ["react", "plan_execute", "auto", None])
async def test_graph_args_for_a_loop_that_takes_none(bare_client, loop):
    r = await _create(bare_client, {"loop": loop, "graph_args": {"max_rounds": 1}})
    assert r.status_code == 422


@pytest.mark.parametrize("graph, given, kept", [
    (REFLEXION, {"success_criteria": " x "}, {"success_criteria": "x", "max_rounds": 3}),
    (REFLEXION, {"success_criteria": "x", "max_rounds": 10},
     {"success_criteria": "x", "max_rounds": 10}),
    (OPTIMIZER, {"rubric": ["x"]}, {"rubric": ["x"], "threshold": 8.0, "max_rounds": 3}),
    (OPTIMIZER, {"rubric": [str(i) for i in range(20)], "threshold": 0, "max_rounds": 1},
     {"rubric": [str(i) for i in range(20)], "threshold": 0.0, "max_rounds": 1}),
    (OPTIMIZER, {"rubric": [" " + "字" * 2000], "threshold": 8},
     {"rubric": ["字" * 2000], "threshold": 8.0, "max_rounds": 3}),
])
async def test_the_record_keeps_the_args_with_their_defaults(
        bare_client, full_semaphore, graph, given, kept):
    _, rid = await start_run(bare_client, "q", loop=graph, graph_args=given)
    run = await _record(bare_client, rid)
    assert (run["loop"], run["graph_args"]) == (graph, kept)


async def test_a_criterion_named_twice_is_scored_once(bare_client, fake_llm):
    fake_llm.load([{"text": "a"},
                   {"json": {"scores": {"c1": 9, "c2": 8}, "total": 9, "critique": ""}}])
    _, rid = await start_run(bare_client, "q", loop=OPTIMIZER,
                             graph_args={"rubric": ["y", "x", " y ", "x"]})
    run = await wait_status(bare_client, rid, "completed")
    assert run["graph_args"]["rubric"] == ["y", "x"]
    [evaluation] = await _of(bare_client, rid, "evaluation")
    assert evaluation["rubric"] == ["y", "x"] and evaluation["scores"] == {"y": 9, "x": 8}


async def test_a_newly_registered_graph_is_listed(cfg, store, fake_llm, client_for, monkeypatch):
    from agentloop.loop.graphs import registry
    from agentloop.loop.graphs.rounds import RoundsArgs
    from agentloop.loop.registry import default_registry

    monkeypatch.setattr(registry, "_graphs", dict(registry._graphs))
    build = lambda deps, args: None  # noqa: E731
    registry.register_graph("graph:mine", build, RoundsArgs, "我的")
    assert default_registry().get("graph:mine").builder is build
    async with _bare(cfg, store, fake_llm, client_for) as client:
        [mine] = [l for l in (await client.get("/loops")).json() if l["name"] == "graph:mine"]
    assert (mine["kind"], mine["description"]) == ("graph", "我的")
    assert mine["args_defaults"] == {"max_rounds": 3}


def test_register_graph():
    from pydantic import BaseModel

    from agentloop.loop.graphs.registry import register_graph
    with pytest.raises(ValueError):
        register_graph("mine", lambda deps, args: None, BaseModel, "")
    with pytest.raises(ValueError):
        register_graph(REFLEXION, lambda deps, args: None, BaseModel, "")


# -- changing loops

@both
@pytest.mark.parametrize("to", ["react", "auto", "plan_execute"])
async def test_from_a_graph_to_a_loop(bare_client, gated_llm, graph, to):
    rid = await _start(bare_client, graph)
    gated_llm.release("初稿")
    await gated_llm.wait_called(2)
    await _post(bare_client, rid, "stop")
    gated_llm.release_turn({"json": _verdict(graph, False)})
    await wait_status(bare_client, rid, "paused")
    await _post(bare_client, rid, "resume", loop=to)
    await gated_llm.wait_called(3)
    if to == "auto":
        offered = gated_llm.requests[2]["output_schema"]["properties"]["loop"]["enum"]
        assert offered == ["react", "plan_execute"]
        gated_llm.release_turn({"json": {"loop": "react", "reason": "r"}})
        await gated_llm.wait_called(4)
    [message] = gated_llm.requests[-1]["messages"]
    assert "原始要求" in _text(message) and "初稿" in _text(message)
    if to != "plan_execute":
        gated_llm.release("done")
        run = await wait_status(bare_client, rid, "completed")
        assert (run["loop"], run["graph_args"], run["result"]) == ("react", None, "done")
        assert await _rounds(bare_client, rid) == [1]


@both
async def test_a_router_that_fails_leaves_the_run_in_its_graph(bare_client, gated_llm, graph):
    rid = await _start(bare_client, graph)
    await gated_llm.wait_called(1)
    await _post(bare_client, rid, "stop")
    gated_llm.release("初稿")
    await wait_status(bare_client, rid, "paused")
    before = await _record(bare_client, rid)
    await _post(bare_client, rid, "resume", loop="auto")
    gated_llm.release_turn({"stop_reason": "refusal"})
    gated_llm.release_turn({"json": _verdict(graph, True)})
    run = await wait_status(bare_client, rid, "completed")
    assert all(run[key] == before[key] for key in ("loop", "graph_args", "thread_id"))


@both
@pytest.mark.parametrize("more", [{}, {"edit_prompt": "更多"}])
async def test_a_graph_cannot_be_switched_to_without_its_args(bare_client, gated_llm, graph, more):
    """resume takes no graph_args, and both graphs need some: 422, and nothing has changed."""
    _, rid = await start_run(bare_client, "q")
    await gated_llm.wait_called(1)
    await _post(bare_client, rid, "stop")
    gated_llm.release("一半")
    await wait_status(bare_client, rid, "paused")
    before = await _record(bare_client, rid)
    reply = await _post(bare_client, rid, "resume", 422, loop=graph, **more)
    assert reply["detail"][0]["loc"] == [
        "body", "graph_args", next(iter(ARGS[graph]))]
    assert await _record(bare_client, rid) == before
    await _post(bare_client, rid, "resume")
    assert (await wait_status(bare_client, rid, "completed"))["result"] == "一半"


@both
async def test_naming_the_graph_the_run_has_changes_nothing(client, rounds_llm, graph):
    rounds_llm.during[2] = lambda: _post(client, rid, "stop")
    rid = await _start(client, graph, max_rounds=4)
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", loop=graph)
    run = await wait_status(client, rid, "completed")
    assert run["graph_args"]["max_rounds"] == 4 and len(run["loop_history"]) == 1
    assert rounds_llm.asked == KINDS and len(await _of(client, rid, "loop.selected")) == 1


# -- stored args that are no longer valid

async def _args_spoilt(client, llm, store, fake_mcp, restart, graph, crashed):
    """A run stopped with an answer, or cut off in its tools, whose stored args then turn out
    not to hold: (a client of the next process, its id)."""
    rid = await _start(client, graph)
    await llm.wait_called(1)
    if crashed:
        reached = asyncio.Event()

        async def stall():
            reached.set()
            await asyncio.Event().wait()

        fake_mcp.stall = stall
        llm.release_turn({"text": "初稿", "tool_calls": [SEARCH]})
        async with asyncio.timeout(5):
            await reached.wait()
    else:
        await _post(client, rid, "stop")
        llm.release("初稿")
        await wait_status(client, rid, "paused")
    await client.services.shutdown()
    fake_mcp.stall = None
    store._runs[rid]["graph_args"] = {"max_rounds": 99}
    return await restart(client), rid


@pytest.mark.parametrize("edit", [{}, {"edit_prompt": "更多"}])
@pytest.mark.parametrize("to", ["react", "plan_execute", "auto", "failed router"])
@pytest.mark.parametrize("crashed", [False, True])
@both
async def test_another_loop_can_take_over_from_args_that_no_longer_hold(
        client, gated_llm, store, fake_mcp, restart, graph, crashed, to, edit):
    client, rid = await _args_spoilt(
        client, gated_llm, store, fake_mcp, restart, graph, crashed)
    await _post(client, rid, "resume", loop="auto" if to == "failed router" else to, **edit)
    await gated_llm.wait_called(2)
    if to in ("auto", "failed router"):
        assert _asks_for(gated_llm.requests[1]) == "router"
        gated_llm.release_turn({"json": {"loop": "react", "reason": "r"}} if to == "auto"
                               else {"stop_reason": "refusal"})
        await gated_llm.wait_called(3)
    if to == "plan_execute":
        assert "steps" in gated_llm.requests[-1]["output_schema"]["properties"]
    [message] = gated_llm.requests[-1]["messages"]
    assert "原始要求" in _text(message) and "初稿" in _text(message)
    assert _text(message).count("更多") == len(edit)
    if to == "plan_execute":
        gated_llm.release_turn({"json": {"steps": ["a"]}})
    gated_llm.release("done")
    if to == "plan_execute":
        gated_llm.release_turn({"json": {"done": True}})
    run = await wait_status(client, rid, "completed")
    loop = to if to == "plan_execute" else "react"
    assert (run["loop"], run["graph_args"], run["result"]) == (loop, None, "done")
    selected = (await _of(client, rid, "loop.selected"))[-1]
    assert selected["loop"] == loop
    if to == "failed router":
        assert selected["reason"] == "Router 失敗，預設 ReAct"


@pytest.mark.parametrize("more", [{}, {"edit_prompt": "x"}, {"loop": "same"}])
@pytest.mark.parametrize("crashed", [False, True])
@both
async def test_stored_args_that_no_longer_hold_fail_the_run(
        client, gated_llm, store, fake_mcp, restart, graph, crashed, more):
    client, rid = await _args_spoilt(
        client, gated_llm, store, fake_mcp, restart, graph, crashed)
    await _post(client, rid, "resume", **{k: graph if k == "loop" else v for k, v in more.items()})
    run = await wait_status(client, rid, "failed")
    assert all(part in run["detail"] for part in ("graph_args", graph, "max_rounds"))
    assert (await _of(client, rid, "run.status"))[-1]["detail"] == run["detail"]
    # The session is free again.
    r = await client.post(f"/sessions/{run['session_id']}/runs", json={"prompt": "q"})
    assert r.status_code == 201


async def test_a_run_whose_stored_args_do_not_hold_can_be_aborted(
        client, gated_llm, store, restart):
    rid = await _start(client, REFLEXION)
    await gated_llm.wait_called(1)
    await client.services.shutdown()
    store._runs[rid]["graph_args"] = None
    client = await restart(client)
    assert (await _post(client, rid, "abort"))["status"] == "aborted"


# -- at random

async def _probe(seed, tools, graph):
    """One run under random stops, edits, resumes, restarts and outages. Every request to the
    LLM is checked by RoundsLLM."""
    rnd = random.Random(seed)
    store, llm = InMemoryStateStore(), RoundsLLM()

    async def delay():
        await asyncio.sleep(rnd.random() * .004)

    llm.delay = delay

    def process():
        services = Services.assemble(L2Config(), store=store, tools=tools, llm=llm)
        _fast(services)
        return services

    services = process()
    sid = (await services.sessions.create())["session_id"]
    rid = (await services.runs.create(sid, CreateRun(
        prompt="q", loop=graph, graph_args=ARGS[graph])))["run_id"]
    texts = []

    async def request():
        runs, text = services.runs, f"<{len(texts)}>"
        kind = rnd.choice(["stop", "edit", "resume", "resume", "resume+"])
        try:
            if kind == "stop":
                await runs.stop(rid)
            elif kind == "edit":
                await runs.edit(rid, EditIn(prompt=text))
                texts.append(text)
            elif kind == "resume":
                await runs.resume(rid, ResumeIn())
            else:
                await runs.resume(rid, ResumeIn(edit_prompt=text))
                texts.append(text)
        except ApiError as error:
            assert error.status in (409, 503)

    for _ in range(25):
        store.fail_commits = rnd.random() < .05
        if rnd.random() < .08:
            await services.shutdown()
            services = process()
            await services.runs.recover()
        await request()
        await asyncio.sleep(rnd.random() * .008)
    store.fail_commits = False
    async with asyncio.timeout(10):
        while (stored := await store.run_get(rid))["status"] != "completed":
            assert stored["status"] != "failed", stored["detail"]
            if stored["status"] == "paused" and not services.runs.committer.unavailable:
                await services.runs.resume(rid, ResumeIn())
            await asyncio.sleep(.002)
    await services.runs.wait_idle()
    await services.shutdown()
    return stored, llm, [ev["data"] for ev in store._events[rid] if ev["type"] == "evaluation"]


@both
async def test_at_random_no_text_and_no_round_is_lost(gateway, graph):
    for seed in range(15):
        stored, llm, evaluations = await _probe(seed, gateway, graph)
        said = stored.get("edits") or []
        assert stored.get("edits_applied", 0) == len(said), seed
        last = llm.requests[-1]
        assert _asks_for(last) == "check" and stored["result"] in _all_text(last), seed
        assert all(_all_text(last).count(text) == 1 for text in said), seed
        rounds = [0] + [e["round"] for e in evaluations]
        assert all(b in (a + 1, 1) and b <= 3 for a, b in zip(rounds, rounds[1:])), seed
        assert evaluations[-1].get("passed", evaluations[-1].get("total") == 9), seed
