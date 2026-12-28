"""Choosing a run's loop: by the Router, within the run, or by the user."""

import asyncio

import pytest
from pydantic import BaseModel

from agentloop.llm.client import LLMError
from agentloop.loop.react import build_react
from agentloop.loop.router import FALLBACK_REASON, route
from conftest import (
    all_events, assert_valid_history, start_run, status, wait_event, wait_status, wait_until)

pytestmark = pytest.mark.usefixtures("valid_requests")

LOOPS = [{"name": "react"}, {"name": "plan_execute"}]
REACT = {"json": {"loop": "react", "reason": "簡單"}}
PLAN = {"json": {"loop": "plan_execute", "reason": "多步驟"}}
FELL_BACK = {"loop": "react", "reason": "Router 失敗，預設 ReAct"}
CHOSEN = {"loop": "react", "reason": "使用者指定"}


# -- the brief's

async def test_router_selects_and_emits(client, fake_llm):
    fake_llm.load([{"json": {"loop": "plan_execute", "reason": "多步驟"}}, {"json": {"steps": ["a"]}}, {"text": "A 完成"}, {"json": {"done": True, "answer": "全部完成"}}, {"text": "t"}])
    sid, rid = await start_run(client, "請分三步完成", loop=None)
    ev = await wait_event(client, rid, "loop.selected")
    assert ev["data"] == {"loop": "plan_execute", "reason": "多步驟"}
    assert "tool_choice" not in fake_llm.requests[0] and fake_llm.requests[0]["output_schema"]


async def test_router_bad_output_falls_back(fake_llm):
    fake_llm.load([{"json": {"loop": "nonsense"}}])
    assert (await route(fake_llm, "q", [{"name": "react"}, {"name": "plan_execute"}]))["loop"] == "react"


# -- helpers

async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


async def _selected(client, rid):
    return [e["data"] for e in await all_events(client, rid) if e["type"] == "loop.selected"]


async def _routing(client, llm, prompt="q", n=1, **kwargs):
    """A run whose Router call is waiting for its answer."""
    _, rid = await start_run(client, prompt, loop=None, **kwargs)
    await llm.wait_called(n)
    return rid


def _is_router(request):
    return "loop" in ((request["output_schema"] or {}).get("properties") or {})


def _texts(request):
    texts = []
    for message in request["messages"]:
        content = message["content"]
        texts += [content] if isinstance(content, str) else [
            b["text"] for b in content if b["type"] == "text"]
    return "\n".join(texts)


# -- route()

@pytest.mark.parametrize("turn", [
    {"json": {"loop": "nonsense", "reason": "x"}}, {"json": {"loop": "react"}},
    {"json": {"loop": "react", "reason": 3}}, {"json": ["react"]}, {"json": None},
    {"text": "react"}, {"stop_reason": "refusal"}, {"stop_reason": "schema_enforcement_failed"}])
async def test_whatever_goes_wrong_is_react(fake_llm, turn):
    fake_llm.load([turn])
    assert await route(fake_llm, "q", LOOPS) == FELL_BACK
    assert FALLBACK_REASON == FELL_BACK["reason"]


async def test_what_the_router_is_asked(fake_llm):
    fake_llm.load([PLAN])
    loops = [{"name": "react", "description": "短的"}, {"name": "plan_execute", "description": "長的"}]
    assert await route(fake_llm, "很長的工作", loops) == PLAN["json"]
    [request] = fake_llm.requests
    assert request["effort"] == "low" and request["tools"] == []
    schema = request["output_schema"]
    assert schema["properties"]["loop"]["enum"] == ["react", "plan_execute"]
    assert schema["additionalProperties"] is False and set(schema["required"]) == {"loop", "reason"}
    assert_valid_history(request["messages"])
    asked = request["system"] + _texts(request)
    assert all(text in asked for text in ("很長的工作", "短的", "長的"))


# -- in a run

@pytest.mark.parametrize("loop", [None, "auto"])
async def test_the_request_does_not_wait_for_the_router(client, gated_llm, loop):
    sid, rid = await start_run(client, "q", loop=loop)  # answered already
    await gated_llm.wait_called(1)
    assert _is_router(gated_llm.requests[0]) and await status(client, rid) == "running"
    assert (await client.get(f"/runs/{rid}")).json()["run"]["loop"] is None
    gated_llm.release_turn(REACT)
    gated_llm.release("done")
    run = await wait_status(client, rid, "completed")
    assert (run["loop"], run["result"]) == ("react", "done")
    assert run["loop_history"] == [{"loop": "react", "thread_id": f"{rid}:0"}]
    assert run["usage"]["tokens"] == 4 and run["usage"]["steps"] == 1  # the Router's too
    assert await _selected(client, rid) == [REACT["json"]]


async def test_only_the_two_loops_are_offered(client, fake_llm):
    client.services.loops.register("other", "loop", build_react)
    fake_llm.load([REACT, {"text": "done"}])
    _, rid = await start_run(client, "q", loop=None)
    await wait_status(client, rid, "completed")
    assert fake_llm.requests[0]["output_schema"]["properties"]["loop"]["enum"] == [
        "react", "plan_execute"]


@pytest.mark.parametrize("turn", [{"stop_reason": "refusal"}, {"json": {"loop": "nonsense"}}])
async def test_a_router_that_fails_does_not_stop_the_run(client, fake_llm, turn):
    fake_llm.load([turn, {"text": "done"}])
    _, rid = await start_run(client, "q", loop=None)
    assert (await wait_status(client, rid, "completed"))["result"] == "done"
    assert await _selected(client, rid) == [FELL_BACK]


async def test_a_loop_the_user_names_is_announced(client, fake_llm):
    fake_llm.load([{"text": "done"}])
    _, rid = await start_run(client, "q", loop="react")
    await wait_status(client, rid, "completed")
    assert await _selected(client, rid) == [CHOSEN] and len(fake_llm.requests) <= 2
    assert not any(_is_router(r) for r in fake_llm.requests)


async def test_the_router_takes_no_graph_args(client):
    sid = (await client.post("/sessions")).json()["session_id"]
    for loop in ({}, {"loop": "auto"}):
        r = await client.post(f"/sessions/{sid}/runs",
                              json={"prompt": "x", "graph_args": {"a": 1}, **loop})
        assert r.status_code == 422


# -- stop, edit, restart around loop.selected

async def test_a_stop_during_the_routing(client, gated_llm):
    """The choice is kept, and not made again."""
    rid = await _routing(client, gated_llm)
    await _post(client, rid, "stop")
    gated_llm.release_turn(PLAN)
    run = await wait_status(client, rid, "paused", reason="user_stop")
    assert run["loop"] == "plan_execute" and len(gated_llm.requests) == 1
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert "steps" in gated_llm.requests[1]["output_schema"]["properties"]
    assert await _selected(client, rid) == [PLAN["json"]]


async def test_a_restart_before_the_choice_routes_again(client, gated_llm, restart):
    rid = await _routing(client, gated_llm)
    client = await restart(client)
    await wait_status(client, rid, "paused", reason="server_restart")
    assert await _selected(client, rid) == []
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert _is_router(gated_llm.requests[1])
    gated_llm.release_turn(PLAN)
    await gated_llm.wait_called(3)
    assert await _selected(client, rid) == [PLAN["json"]]


async def test_a_restart_after_the_choice_does_not(client, gated_llm, restart):
    rid = await _routing(client, gated_llm)
    gated_llm.release_turn(PLAN)
    await gated_llm.wait_called(2)
    client = await restart(client)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(3)
    assert [_is_router(r) for r in gated_llm.requests] == [True, False, False]
    assert (await client.get(f"/runs/{rid}")).json()["run"]["loop"] == "plan_execute"
    assert await _selected(client, rid) == [PLAN["json"]]


@pytest.mark.parametrize("choice", [REACT, PLAN])
async def test_an_edit_during_the_routing_is_in_the_first_request(client, gated_llm, choice):
    rid = await _routing(client, gated_llm)
    await _post(client, rid, "edit", prompt="只看 docs")
    gated_llm.release_turn(choice)
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]).count("只看 docs") == 1
    assert_valid_history(gated_llm.requests[1]["messages"])
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert (run["edits"], run["edits_applied"]) == (["只看 docs"], 1)


@pytest.mark.parametrize("choice", [REACT, PLAN])
async def test_an_edit_before_the_routing_reaches_the_router_too(
        client, gated_llm, restart, choice):
    rid = await _routing(client, gated_llm)
    client = await restart(client)
    await _post(client, rid, "resume", edit_prompt="只看 docs")
    await gated_llm.wait_called(2)
    assert _is_router(gated_llm.requests[1]) and "只看 docs" in _texts(gated_llm.requests[1])
    client = await restart(client)  # and it is not lost before it is in the thread
    await _post(client, rid, "resume")
    await gated_llm.wait_called(3)
    assert "只看 docs" in _texts(gated_llm.requests[2])
    gated_llm.release_turn(choice)
    await gated_llm.wait_called(4)
    assert _texts(gated_llm.requests[3]).count("只看 docs") == 1


async def test_an_edit_right_behind_the_resume_waits_for_the_router(client, gated_llm, restart):
    """It takes the run's lock before the run's task does: the thread is not begun yet."""
    rid = await _routing(client, gated_llm)
    client = await restart(client)
    await asyncio.gather(_post(client, rid, "resume"), _post(client, rid, "edit", prompt="快"))
    await gated_llm.wait_called(2)
    assert _is_router(gated_llm.requests[1]) and "快" in _texts(gated_llm.requests[1])
    gated_llm.release_turn(PLAN)
    await gated_llm.wait_called(3)
    assert "steps" in gated_llm.requests[2]["output_schema"]["properties"]
    assert _texts(gated_llm.requests[2]).count("快") == 1


async def test_a_run_stopped_while_queued_is_routed_when_resumed(client, gated_llm, full_semaphore):
    _, rid = await start_run(client, "q", loop=None)
    await _post(client, rid, "stop")
    assert gated_llm.requests == []
    client.services.runs._semaphore.release()
    await _post(client, rid, "resume")
    await gated_llm.wait_called(1)
    assert _is_router(gated_llm.requests[0])


@pytest.mark.parametrize("loop", ["react", "plan_execute"])
async def test_the_user_may_choose_before_the_router_has(client, gated_llm, full_semaphore, loop):
    _, rid = await start_run(client, "q", loop=None)
    await _post(client, rid, "stop")
    client.services.runs._semaphore.release()
    await _post(client, rid, "resume", loop=loop, edit_prompt="快")
    await gated_llm.wait_called(1)
    assert not _is_router(gated_llm.requests[0])
    assert all(_texts(gated_llm.requests[0]).count(t) == 1 for t in ("q", "快"))
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert run["loop"] == loop
    assert run["loop_history"] == [{"loop": loop, "thread_id": f"{rid}:0"}]
    assert await _selected(client, rid) == [{"loop": loop, "reason": "使用者指定"}]


class _Defaults(BaseModel):
    rounds: int = 3


class _Required(BaseModel):
    criteria: str
    rounds: int = 3


def _register_graph(client, model, seen):
    def build(deps, args):
        seen.append(args)
        return build_react(deps)

    client.services.loops.register("graph:x", "graph", build, args_model=model)


@pytest.mark.parametrize("more", [{}, {"edit_prompt": "快"}])
async def test_a_graph_chosen_before_the_router_has_gets_its_defaults(
        client, gated_llm, full_semaphore, more):
    seen = []
    _register_graph(client, _Defaults, seen)
    _, rid = await start_run(client, "q", loop=None)
    await _post(client, rid, "stop")
    client.services.runs._semaphore.release()
    await _post(client, rid, "resume", loop="graph:x", **more)
    gated_llm.release("done")
    run = await wait_status(client, rid, "completed")
    assert (run["loop"], run["graph_args"]) == ("graph:x", {"rounds": 3})
    assert seen and all(args == _Defaults() for args in seen)
    assert ("快" in _texts(gated_llm.requests[0])) == bool(more)


@pytest.mark.parametrize("more", [{}, {"edit_prompt": "快"}])
async def test_a_graph_that_needs_args_cannot_be_chosen_so(
        client, gated_llm, full_semaphore, more):
    _register_graph(client, _Required, [])
    _, rid = await start_run(client, "q", loop=None)
    await _post(client, rid, "stop")
    before = (await client.get(f"/runs/{rid}")).json()["run"]
    client.services.runs._semaphore.release()
    reply = await client.post(f"/runs/{rid}/resume", json={"loop": "graph:x", **more})
    assert reply.status_code == 422
    assert reply.json()["detail"][0]["loc"] == ["body", "graph_args", "criteria"]
    assert (await client.get(f"/runs/{rid}")).json()["run"] == before
    await _post(client, rid, "resume")  # it can still go on
    await gated_llm.wait_called(1)
    assert _is_router(gated_llm.requests[0])


async def test_an_outage_as_the_choice_is_stored(client, gated_llm, store):
    committer = client.services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.01,), 0.05
    rid = await _routing(client, gated_llm)
    store.fail_commits = True
    gated_llm.release_turn(PLAN)
    await wait_status(client, rid, "paused", reason="state_unavailable")
    store.fail_commits = False
    await wait_event(client, rid, "loop.selected")

    async def down():
        return committer.unavailable

    await wait_until(down, lambda unavailable: not unavailable)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert not _is_router(gated_llm.requests[1])
    assert await _selected(client, rid) == [PLAN["json"]]


async def test_abort_before_the_choice(client, gated_llm, restart, store):
    rid = await _routing(client, gated_llm)
    client = await restart(client)
    await _post(client, rid, "abort")
    assert (await store.run_get(rid))["status"] == "aborted"


# -- resume(loop="auto")

async def _stopped_react(client, llm):
    _, rid = await start_run(client, "q")
    await llm.wait_called(1)
    await _post(client, rid, "stop")
    llm.release(text="一半")
    await wait_status(client, rid, "paused")
    return rid


async def test_auto_to_the_same_loop_stays_in_the_thread(client, gated_llm):
    rid = await _stopped_react(client, gated_llm)
    await _post(client, rid, "resume", loop="auto", edit_prompt="再來")
    await gated_llm.wait_called(2)
    assert _is_router(gated_llm.requests[1]) and "再來" in _texts(gated_llm.requests[1])
    gated_llm.release_turn(REACT)
    await gated_llm.wait_called(3)
    assert [m["role"] for m in gated_llm.requests[2]["messages"]] == ["user", "assistant", "user"]
    assert _texts(gated_llm.requests[2]).count("再來") == 1
    gated_llm.release("done")
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "done" and len(run["loop_history"]) == 1
    assert await _selected(client, rid) == [CHOSEN, REACT["json"]]


async def test_auto_to_another_loop_hands_over(client, gated_llm, restart):
    rid = await _stopped_react(client, gated_llm)
    await _post(client, rid, "resume", loop="auto", edit_prompt="再來")
    await gated_llm.wait_called(2)
    client = await restart(client)  # the routing asked for is not forgotten
    await _post(client, rid, "resume")
    await gated_llm.wait_called(3)
    assert _is_router(gated_llm.requests[2])
    gated_llm.release_turn(PLAN)
    await gated_llm.wait_called(4)
    assert all(_texts(gated_llm.requests[3]).count(t) == 1 for t in ("一半", "再來"))
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert (run["loop"], run["thread_id"]) == ("plan_execute", f"{rid}:1")
    assert [h["loop"] for h in run["loop_history"]] == ["react", "plan_execute"]
    assert run["edits_applied"] == 1
    assert await _selected(client, rid) == [CHOSEN, PLAN["json"]]


@pytest.mark.parametrize("failure", [{"stop_reason": "refusal"}, {"json": {"loop": "nonsense"}}])
async def test_a_router_that_fails_keeps_the_loop_there_is(client, gated_llm, failure):
    """A passing error does not drop a plan."""
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a", "b"]}})
    await gated_llm.wait_called(2)
    await _post(client, rid, "stop")
    gated_llm.release("1")
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", loop="auto", edit_prompt="再來")
    gated_llm.release_turn(failure)
    await gated_llm.wait_called(4)
    assert "done" in gated_llm.requests[3]["output_schema"]["properties"]
    assert _texts(gated_llm.requests[3]).count("再來") == 1
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert run["loop"] == "plan_execute" and len(run["loop_history"]) == 1
    assert (await _selected(client, rid))[-1] == {
        "loop": "plan_execute", "reason": "Router 失敗，維持 plan_execute"}


async def test_auto_and_an_edit_during_the_routing(client, gated_llm):
    rid = await _stopped_react(client, gated_llm)
    await _post(client, rid, "resume", loop="auto")
    await gated_llm.wait_called(2)
    await _post(client, rid, "edit", prompt="再來")
    gated_llm.release_turn(PLAN)
    await gated_llm.wait_called(3)
    assert _texts(gated_llm.requests[2]).count("再來") == 1
    assert (await client.get(f"/runs/{rid}")).json()["run"]["edits_applied"] == 1


async def test_a_named_loop_ends_a_routing_asked_for(client, gated_llm, restart):
    rid = await _stopped_react(client, gated_llm)
    await _post(client, rid, "resume", loop="auto")
    await gated_llm.wait_called(2)
    client = await restart(client)
    await _post(client, rid, "resume", loop="react", edit_prompt="再來")
    await gated_llm.wait_called(3)
    assert not _is_router(gated_llm.requests[2])
    assert (await client.get(f"/runs/{rid}")).json()["run"]["loop_history"][0]["loop"] == "react"


async def test_a_limit_is_checked_before_the_router(client, fake_llm):
    fake_llm.load([{"text": "", "tool_calls": [{"name": "l3__search", "input": {"query": "x"}}],
                    "usage": {"input_tokens": 100, "output_tokens": 0}}])
    _, rid = await start_run(client, "q", limits={"tokens": 50})
    await wait_status(client, rid, "paused", reason="limit_tokens")
    await _post(client, rid, "resume", loop="auto")
    await wait_event(client, rid, "limit.reached", nth=2)
    await wait_status(client, rid, "paused", reason="limit_tokens")
    assert len(fake_llm.requests) == 1
    fake_llm.load([REACT, {"text": "done"}])
    await _post(client, rid, "resume", limits={"tokens": 5000})
    await wait_status(client, rid, "completed")
    assert _is_router(fake_llm.requests[1])


async def test_an_error_that_is_no_llm_error_is_not_hidden():
    class Broken:
        async def complete(self, **_):
            raise RuntimeError("a bug")

    class Down:
        async def complete(self, **_):
            raise LLMError("no network")

    with pytest.raises(RuntimeError):
        await route(Broken(), "q", LOOPS)
    assert await route(Down(), "q", LOOPS) == FELL_BACK
