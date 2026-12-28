"""The plan-and-execute loop: planning, a conversation of its own for each step, replanning,
and every request landing at each of its nodes."""

import asyncio
import copy
import random

import pytest

from agentloop.config import L2Config
from agentloop.llm.client import LLMResponse, Usage
from agentloop.loop.plan_execute import MAX_STEPS
from agentloop.loop.state import UNEXECUTED, append_only, first_input
from agentloop.mcp.state_store import InMemoryStateStore
from agentloop.models import ApiError, CreateRun, EditIn, ResumeIn
from agentloop.web.app import Services
from conftest import (
    all_events, assert_valid_history, assert_valid_requests, start_run, wait_event,
    wait_run_events, wait_status)

pytestmark = pytest.mark.usefixtures("valid_requests")

SEARCH = {"name": "l3__search", "input": {"query": "x"}}
EDIT = {"name": "l3__code_edit",
        "input": {"uri": "code://r/a.py#f", "op": "replace", "new_code": "new", "dry_run": False}}


# -- the brief's

async def test_plan_execute_progress_and_replan(client, fake_llm):
    fake_llm.load([{"json": {"steps": ["查 A", "查 B"]}}, {"text": "A=1"}, {"json": {"done": False, "plan": ["查 B", "合併"]}},
                   {"text": "B=2"}, {"json": {"done": False}}, {"text": "合併=3"}, {"json": {"done": True, "answer": "3"}}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="plan_execute")
    events = await wait_run_events(client, rid, until="run.result")
    plans = [e["data"]["plan"] for e in events if e["type"] == "plan.updated"]
    assert plans == [["查 A", "查 B"], ["查 A", "查 B", "合併"]]
    assert [e["data"]["current"] for e in events if e["type"] == "progress"][-1] == 3 and events[-1]["data"]["text"] == "3"


# -- helpers

async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


async def _of(client, rid, type):
    return [e["data"] for e in await all_events(client, rid) if e["type"] == type]


def _asks_for(request):
    """What a request is: "planner", "replan" or "step"."""
    properties = (request["output_schema"] or {}).get("properties") or {}
    return "planner" if "steps" in properties else "replan" if "done" in properties else "step"


def _text(message):
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if b["type"] == "text")


def _all_text(request):
    return "\n".join(_text(m) for m in request["messages"])


async def _planned(client, llm, script, **kwargs):
    """A plan run over the script, completed: its record."""
    llm.load(script)
    _, rid = await start_run(client, "原始要求", loop="plan_execute", **kwargs)
    run = await wait_status(client, rid, "completed")
    assert_valid_requests(llm)
    return run


class PlannedLLM:
    """Plans 甲 and 乙, looks something up in each step, and answers from what it is sent
    alone, so that a call made again gets the same answer. Every request has to be valid.
    `during` is awaited in the call of that number."""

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
        kind, said = _asks_for(request), _all_text(request)
        answer, content, stop = None, [], "end_turn"
        if kind == "planner":
            answer = {"steps": ["做甲", "做乙"]}
        elif kind == "replan":
            done = "乙的結果" in said
            answer = {"done": True, "answer": "完成"} if done else {"done": False}
        elif kind == "step":
            looked = any(b["type"] == "tool_result" and not b["is_error"] for m in messages
                         if m["role"] == "user" and isinstance(m["content"], list)
                         for b in m["content"])
            if looked:
                step = "乙" if "甲的結果" in _text(messages[0]) else "甲"
                content = [{"type": "text", "text": f"{step}的結果"}]
            else:
                self._calls += 1
                stop = "tool_use"
                content = [{"type": "tool_use", "id": f"tu{self._calls}", **SEARCH}]
        else:
            content = [{"type": "text", "text": "標題"}]
        response = LLMResponse(content=content, stop_reason=stop, compacted=False,
                               context_tokens=1, model="x",
                               usage=Usage(input_tokens=1, output_tokens=1))
        if answer is not None:
            response["json"] = answer
        return response

    @property
    def asked(self):
        return [_asks_for(r) for r in self.requests]


# What a run of PlannedLLM asks for, undisturbed.
KINDS = ["planner", "step", "step", "replan", "step", "step", "replan"]


@pytest.fixture
def planned_llm():
    return PlannedLLM()


@pytest.fixture(autouse=True)
def no_titles(monkeypatch):
    """A title's LLM call would be among the requests."""
    monkeypatch.setattr("agentloop.sessions.SessionService.start_auto_title",
                        lambda *args: None)


# -- what each node is sent, and what it announces

async def test_each_step_is_a_conversation_of_its_own(client, fake_llm, store):
    run = await _planned(client, fake_llm, [
        {"json": {"steps": ["查 A", "查 B"]}},
        {"thinking": "嗯", "tool_calls": [SEARCH]}, {"text": "A=1"}, {"json": {"done": False}},
        {"text": "B=2"}, {"json": {"done": True, "answer": "3"}}])
    planner, first, second, replan, third, last = fake_llm.requests
    assert [_asks_for(r) for r in fake_llm.requests] == [
        "planner", "step", "step", "replan", "step", "replan"]
    for request in (planner, replan, last):
        assert request["tools"] == [] and len(request["messages"]) == 1
        assert request["output_schema"]["additionalProperties"] is False
        assert "原始要求" in _all_text(request)
    [opening] = first["messages"]
    assert "原始要求" in _text(opening) and "查 A" in _text(opening)
    assert "查 B" not in _text(opening) and first["tools"]
    assert second["messages"][0] == opening and len(second["messages"]) == 3
    [opening] = third["messages"]
    assert all(t in _text(opening) for t in ("原始要求", "查 A", "A=1", "查 B"))
    assert all(t in _all_text(replan) for t in ("查 A", "A=1", "查 B"))
    assert all(t in _all_text(last) for t in ("A=1", "B=2"))
    # planner, (agent, tools, agent), replan, agent, replan
    assert run["usage"]["steps"] == 7 and run["usage"]["tokens"] == 12
    # The thread's history has every step's conversation, unaltered.
    values = await _values(client, run)
    messages = values["messages"]
    assert messages[1:5] == [*second["messages"], {"role": "assistant", "content": [
        {"type": "text", "text": "A=1"}]}]
    assert messages[5] == opening and len(messages) == 7


async def _values(client, run):
    checkpoint = await client.services.runs.checkpointer.aget_tuple(
        {"configurable": {"thread_id": run["thread_id"]}})
    return checkpoint.checkpoint["channel_values"]


async def test_progress_counts_the_steps_of_the_plan(client, fake_llm):
    run = await _planned(client, fake_llm, [
        {"json": {"steps": ["a", "b", "c"]}}, {"tool_calls": [SEARCH]}, {"text": "1"},
        {"json": {"done": False}}, {"text": "2"}, {"json": {"done": False, "plan": ["d"]}},
        {"text": "3"}, {"json": {"done": True, "answer": "x"}}])
    progress = await _of(client, run["run_id"], "progress")
    assert {p["mode"] for p in progress} == {"plan"}  # none of react's own
    assert [(p["current"], p["total"]) for p in progress] == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert [p["label"] for p in progress][:3] == ["a", "b", "d"]
    assert run["progress"] == progress[-1]
    # The whole plan each time, and how many of its steps are done.
    assert await _of(client, run["run_id"], "plan.updated") == [
        {"plan": ["a", "b", "c"], "completed": 0}, {"plan": ["a", "b", "d"], "completed": 2}]


async def test_a_long_result_is_cut_in_the_next_steps_opening(client, fake_llm):
    await _planned(client, fake_llm, [
        {"json": {"steps": ["a", "b"]}}, {"text": "長" * 50_000}, {"json": {"done": False}},
        {"text": "2"}, {"json": {"done": True, "answer": "x"}}])
    assert len(_all_text(fake_llm.requests[3])) < 2_000
    assert 2_000 < len(_all_text(fake_llm.requests[2])) < 30_000


async def test_a_step_with_an_empty_answer(client, fake_llm):
    """Its conversation ends with the user; the next one is not joined onto it."""
    await _planned(client, fake_llm, [
        {"json": {"steps": ["a", "b"]}}, {"tool_calls": [SEARCH]}, {},
        {"json": {"done": False}}, {"tool_calls": [SEARCH]}, {"text": "2"},
        {"json": {"done": True, "answer": "x"}}])
    assert [len(r["messages"]) for r in fake_llm.requests] == [1, 1, 3, 1, 1, 3, 1]


def test_a_message_that_opens_a_segment_joins_nothing():
    old = [{"role": "user", "content": "a"}]
    opening = {"role": "user", "content": "b", "opens_segment": True}
    assert append_only(old, [opening]) == [*old, {"role": "user", "content": "b"}]
    assert first_input("a", "b")["said"] == ["a", "b"]


# -- the plan and the replan are checked

@pytest.mark.parametrize("bad", [
    {"steps": []}, {"steps": ["", "  "]}, {"steps": [str(i) for i in range(MAX_STEPS + 1)]},
    {"steps": "a"}, {"steps": [1]}, {}, ["a"], None])
async def test_a_bad_plan_is_asked_for_again(client, fake_llm, bad):
    assert MAX_STEPS == 10
    run = await _planned(client, fake_llm, [
        {"json": bad}, {"json": {"steps": ["a"]}}, {"text": "1"},
        {"json": {"done": True, "answer": "x"}}])
    assert run["usage"]["tokens"] == 8  # the bad one was paid for
    assert await _of(client, run["run_id"], "plan.updated") == [
        {"plan": ["a"], "completed": 0}]


async def test_a_plan_bad_every_time_pauses_the_run(client, fake_llm):
    fake_llm.load([{"json": {"steps": []}}] * 3)
    _, rid = await start_run(client, "q", loop="plan_execute")
    run = await wait_status(client, rid, "paused", reason="llm_error")
    assert run["detail"] and run["usage"]["tokens"] == 6 and run["usage"]["steps"] == 0
    fake_llm.load([{"json": {"steps": ["a"]}}, {"text": "1"}, {"json": {"done": True}}])
    await _post(client, rid, "resume")
    assert (await wait_status(client, rid, "completed"))["result"] == "1"


async def test_ten_steps_are_a_plan(client, fake_llm):
    steps = [f"s{i}" for i in range(MAX_STEPS)]
    run = await _planned(client, fake_llm, [
        {"json": {"steps": steps}}, {"text": "1"},
        {"json": {"done": False, "plan": [*steps, "one more"]}},  # 11: asked again
        {"json": {"done": False, "plan": steps}}, {"text": "2"},
        {"json": {"done": True, "answer": "x"}}])
    assert [(p["current"], p["total"]) for p in await _of(client, run["run_id"], "progress")] == [
        (0, 10), (1, 11), (2, 2)]


@pytest.mark.parametrize("replan, result, plans", [
    ({"done": True, "answer": "A"}, "A", 1),
    ({"done": True}, "1", 1),
    ({"done": True, "answer": "  "}, "1", 1),
    ({"done": True, "plan": ["b"]}, "1", 1),
    ({"done": False, "plan": []}, "1", 1),
])
async def test_ways_to_be_done(client, fake_llm, replan, result, plans):
    run = await _planned(client, fake_llm, [
        {"json": {"steps": ["a", "b"]}}, {"text": "1"}, {"json": replan}])
    assert run["result"] == result
    assert len(await _of(client, run["run_id"], "plan.updated")) == plans
    assert run["progress"]["current"] == run["progress"]["total"] == 1


async def test_no_steps_left_and_not_done_is_done(client, fake_llm):
    run = await _planned(client, fake_llm, [
        {"json": {"steps": ["a"]}}, {"text": "1"}, {"json": {"done": False}}])
    assert run["result"] == "1"


async def test_the_same_plan_again_is_no_update(client, fake_llm):
    run = await _planned(client, fake_llm, [
        {"json": {"steps": ["a", "b"]}}, {"text": "1"}, {"json": {"done": False, "plan": ["b"]}},
        {"text": "2"}, {"json": {"done": True, "answer": "x"}}])
    assert len(await _of(client, run["run_id"], "plan.updated")) == 1


# -- LLM failures and limits

@pytest.mark.parametrize("failure", ["refusal", "schema_enforcement_failed", "max_tokens"])
@pytest.mark.parametrize("at", range(4))
async def test_an_llm_failure_at_any_node_can_be_resumed(client, fake_llm, failure, at):
    script = [{"json": {"steps": ["a"]}}, {"tool_calls": [SEARCH]}, {"text": "1"},
              {"json": {"done": True, "answer": "x"}}]
    fake_llm.load([*script[:at], {"stop_reason": failure}])
    _, rid = await start_run(client, "q", loop="plan_execute")
    run = await wait_status(client, rid, "paused", reason="llm_error")
    assert (run["detail"] == "refusal") == (failure == "refusal")
    assert ("output truncated (max_tokens)" == run["detail"]) == (failure == "max_tokens")
    fake_llm.load(script[at:])
    await _post(client, rid, "resume")
    assert (await wait_status(client, rid, "completed"))["result"] == "x"
    assert len(fake_llm.requests) == 5
    assert fake_llm.requests[at]["messages"] == fake_llm.requests[at + 1]["messages"]
    assert_valid_requests(fake_llm)


async def test_the_step_limit_is_checked_before_every_llm_node(client, planned_llm):
    """One more step at a time: each pause is before an LLM call, none is made twice."""
    _, rid = await start_run(client, "q", loop="plan_execute", limits={"steps": 1})
    pauses = 0
    while True:
        run = await _rests(client, rid)
        if run["status"] == "completed":
            break
        assert run["pause_reason"] == "limit_steps"
        assert run["usage"]["steps"] >= run["limits"]["steps"]
        pauses += 1
        await _post(client, rid, "resume", limits={"steps": run["usage"]["steps"] + 1})
    assert planned_llm.asked == KINDS and pauses == 6
    assert run["result"] == "完成" and run["usage"]["steps"] == 9


async def _rests(client, rid):
    while True:
        run = (await client.get(f"/runs/{rid}")).json()["run"]
        if run["status"] in ("paused", "completed", "failed", "awaiting_approval"):
            return run
        await asyncio.sleep(.01)


async def test_structured_calls_count_toward_the_token_limit(client, fake_llm):
    spent = {"usage": {"input_tokens": 40, "output_tokens": 10}}
    fake_llm.load([{"json": {"steps": ["a"]}, **spent}, {"text": "1", **spent}])
    _, rid = await start_run(client, "q", loop="plan_execute", limits={"tokens": 100})
    run = await wait_status(client, rid, "paused", reason="limit_tokens")  # before the replan
    assert run["usage"]["tokens"] == 100
    fake_llm.load([{"json": {"done": True, "answer": "x"}, **spent}])
    await _post(client, rid, "resume", limits={"tokens": 1000})
    assert (await wait_status(client, rid, "completed"))["usage"]["tokens"] == 150


async def test_a_limit_between_two_tries_at_a_plan(client, fake_llm):
    spent = {"usage": {"input_tokens": 40, "output_tokens": 10}}
    fake_llm.load([{"json": {"steps": []}, **spent}])
    _, rid = await start_run(client, "q", loop="plan_execute", limits={"tokens": 50})
    await wait_status(client, rid, "paused", reason="limit_tokens")
    assert len(fake_llm.requests) == 1


# -- stop, crash and edit during each LLM call and the tools

@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.parametrize("at", range(1, 8))
async def test_a_stop_at_any_node(client, planned_llm, fake_mcp, restart, at, restarts):
    planned_llm.during[at] = lambda: _post(client, rid, "stop")
    _, rid = await start_run(client, "q", loop="plan_execute")
    await wait_status(client, rid, "paused", reason="user_stop")
    assert len(planned_llm.requests) == at
    resumed = await restart(client) if restarts else client
    await _post(resumed, rid, "resume")
    run = await wait_status(resumed, rid, "completed")
    assert run["result"] == "完成" and planned_llm.asked == KINDS  # nothing was asked twice
    assert len(fake_mcp.calls("search")) == 2 and run["usage"]["steps"] == 9
    assert len(await _of(resumed, rid, "plan.updated")) == 1


@pytest.mark.parametrize("at", range(1, 8))
async def test_a_crash_at_any_node(client, planned_llm, fake_mcp, restart, at):
    reached, never = asyncio.Event(), asyncio.Event()

    async def hang():
        reached.set()
        await never.wait()

    planned_llm.during[at] = hang
    _, rid = await start_run(client, "q", loop="plan_execute")
    await reached.wait()
    client = await restart(client)
    await wait_status(client, rid, "paused", reason="server_restart")
    await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    # Only the call that was cut off is made again.
    assert planned_llm.asked == [*KINDS[:at], *KINDS[at - 1:]]
    assert planned_llm.requests[at - 1] == planned_llm.requests[at]
    assert run["result"] == "完成" and len(fake_mcp.calls("search")) == 2
    assert run["usage"]["steps"] == 9


@pytest.mark.parametrize("how", ["edit", "resume", "crash"])
@pytest.mark.parametrize("at, then", [
    (1, "planner"), (2, "step"), (3, "replan"), (4, "replan"), (5, "step"), (6, "replan"),
    (7, "replan")])
async def test_an_edit_at_any_node(client, planned_llm, restart, at, then, how):
    """In a step it joins the conversation; anywhere else the plan is made anew with it. how:
    by /edit, with the resume after a stop, or by /edit and a restart before it is applied."""
    if how == "resume":
        planned_llm.during[at] = lambda: _post(client, rid, "stop")
    else:
        async def edit():
            await _post(client, rid, "edit", prompt="改成丙")
            if how == "crash":
                edited.set()
                await asyncio.Event().wait()

        planned_llm.during[at] = edit
    edited = asyncio.Event()
    _, rid = await start_run(client, "原始要求", loop="plan_execute")
    n = at  # the index of the first request with the edit
    if how == "resume":
        await wait_status(client, rid, "paused", reason="user_stop")
        await _post(client, rid, "resume", edit_prompt="改成丙")
    elif how == "crash":
        await edited.wait()
        client = await restart(client)
        await _post(client, rid, "resume")
        # Its step is not done: a conversation not begun yet is still the plan's to change.
        then = ["planner", "planner", "step", "replan", "replan", "step", "replan"][at - 1]
    run = await wait_status(client, rid, "completed")
    requests = planned_llm.requests
    assert all("改成丙" not in _all_text(r) for r in requests[:n])
    assert _asks_for(requests[n]) == then
    if then == "step":
        assert _text(requests[n]["messages"][-1]).endswith("改成丙")
        if how != "crash":  # its call was not run
            assert [b["content"] for b in requests[n]["messages"][-1]["content"]
                    if b["type"] == "tool_result"] == [UNEXECUTED]
    assert _all_text(requests[n]).count("改成丙") == 1
    # Every later plan and every later step is told, too: once.
    later = [r for r in requests[n:] if _asks_for(r) != "step" or len(r["messages"]) == 1]
    assert later and all(_all_text(r).count("改成丙") == 1 for r in later)
    assert run["result"] == "完成" and run["edits_applied"] == 1
    # No step was recorded twice, whatever was planned again.
    assert [c["step"] for c in (await _values(client, run))["completed"]] == ["做甲", "做乙"]


async def test_a_replan_after_an_edit_can_change_the_plan(client, gated_llm):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a", "b"]}})
    gated_llm.release("1")
    await gated_llm.wait_called(3)
    await _post(client, rid, "edit", prompt="再加 c")
    gated_llm.release_turn({"json": {"done": False}})
    await gated_llm.wait_called(4)
    assert "再加 c" in _all_text(gated_llm.requests[3])
    gated_llm.release_turn({"json": {"done": False, "plan": ["c"]}})
    await gated_llm.wait_called(5)
    [opening] = gated_llm.requests[4]["messages"]  # b's was never sent
    assert "只做這一步：\nc" in _text(opening) and "\nb" not in _text(opening)
    assert [d["plan"] for d in await _of(client, rid, "plan.updated")] == [
        ["a", "b"], ["a", "c"]]


async def test_a_replan_is_told_which_texts_are_new_to_it(client, gated_llm):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a", "b"]}})
    await gated_llm.wait_called(2)
    await _post(client, rid, "edit", prompt="再加 c")
    for turn in ({"text": "1"}, {"json": {"done": False}}, {"text": "2"}):
        gated_llm.release_turn(turn)
    await gated_llm.wait_called(5)
    first, second = (_all_text(r) for r in gated_llm.requests if _asks_for(r) == "replan")
    assert "依此調整：\n再加 c" in first
    assert "使用者的要求：\nq\n\n再加 c" in second and "依此調整" not in second


async def test_an_edit_racing_the_answer_of_the_run(client, gated_llm):
    """The answer given is not the result; the steps done are kept."""
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a"]}})
    gated_llm.release("1")
    await gated_llm.wait_called(3)
    await _post(client, rid, "edit", prompt="再加 c")
    gated_llm.release_turn({"json": {"done": True, "answer": "舊"}})
    gated_llm.release_turn({"json": {"done": False, "plan": ["c"]}})
    gated_llm.release("2")
    gated_llm.release_turn({"json": {"done": True}})
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "2" and run["progress"]["current"] == 2


@pytest.mark.parametrize("replan", [{"done": False}, {"done": False, "plan": []}])
async def test_an_edit_the_replan_makes_nothing_of_is_the_next_step(client, gated_llm, replan):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a"]}})
    gated_llm.release("1")
    await gated_llm.wait_called(3)
    await _post(client, rid, "edit", prompt="再加 c")
    gated_llm.release_turn({"json": {"done": True, "answer": "舊"}})
    gated_llm.release_turn({"json": replan})
    await gated_llm.wait_called(5)
    assert _asks_for(gated_llm.requests[4]) == "step"
    assert _all_text(gated_llm.requests[4]).endswith("只做這一步：\n再加 c")
    gated_llm.release("2")
    gated_llm.release_turn({"json": {"done": False}})  # the edit is taken: now this is the end
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "2" and run["progress"]["current"] == 2
    assert [d["plan"] for d in await _of(client, rid, "plan.updated")] == [
        ["a"], ["a", "再加 c"]]


async def test_an_edit_the_step_has_answered_is_no_step_again(client, gated_llm):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a"]}})
    await gated_llm.wait_called(2)
    await _post(client, rid, "edit", prompt="再加 c")
    gated_llm.release_turn({"tool_calls": [SEARCH]})
    gated_llm.release("1 和 c")
    gated_llm.release_turn({"json": {"done": False}})
    assert (await wait_status(client, rid, "completed"))["result"] == "1 和 c"
    assert _text(gated_llm.requests[2]["messages"][-1]) == "再加 c"


async def test_an_edit_at_a_limit(client, planned_llm):
    """Paused before the first step, whose plan is made anew, and before the replan."""
    _, rid = await start_run(client, "q", loop="plan_execute", limits={"steps": 1})
    await wait_status(client, rid, "paused", reason="limit_steps")
    await _post(client, rid, "resume", edit_prompt="甲句", limits={"steps": 5})
    await wait_status(client, rid, "paused", reason="limit_steps")
    assert planned_llm.asked == ["planner", "planner", "step", "step"]
    await _post(client, rid, "resume", edit_prompt="乙句", limits={"steps": 50})
    await wait_status(client, rid, "completed")
    assert planned_llm.asked[4:] == KINDS[3:]
    assert all(t in _all_text(planned_llm.requests[4]) for t in ("甲句", "乙句", "甲的結果"))


# -- approvals in a step

async def _asked(client, rid, total):
    await wait_event(client, rid, "approval.requested", nth=total)
    await wait_status(client, rid, "awaiting_approval")
    return (await _of(client, rid, "approval.requested"))[-1]


async def _approve(client, rid, asked, expect=200):
    r = await client.post(f"/runs/{rid}/approvals/{asked['approval_id']}",
                          json={"decision": "approve"})
    assert r.status_code == expect, r.text


def _made(fake_mcp):
    return len(fake_mcp.calls("code_edit", dry_run=False))


AFTER = [{"text": "改好了"}, {"json": {"done": True, "answer": "x"}}]


async def test_an_edit_of_code_in_a_step_is_approved(client, fake_llm, fake_mcp):
    fake_llm.load([{"json": {"steps": ["a", "b"]}}, {"text": "1"}, {"json": {"done": False}},
                   {"tool_calls": [EDIT]}, *AFTER])
    _, rid = await start_run(client, "q", loop="plan_execute")
    asked = await _asked(client, rid, 1)
    assert asked["preview"]["diff"] and _made(fake_mcp) == 0
    await _approve(client, rid, asked)
    assert (await wait_status(client, rid, "completed"))["result"] == "x"
    assert _made(fake_mcp) == 1
    assert fake_mcp.calls("code_edit", dry_run=False)[0]["expected_hash"]
    assert_valid_requests(fake_llm)


@pytest.mark.parametrize("how", ["stop", "restart"])
async def test_an_approval_in_a_step_does_not_outlive_a_pause(
        client, fake_llm, fake_mcp, restart, how):
    fake_llm.load([{"json": {"steps": ["a"]}}, {"tool_calls": [EDIT]}, *AFTER])
    _, rid = await start_run(client, "q", loop="plan_execute")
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
    assert _made(fake_mcp) == 1 and len(fake_llm.requests) == 4
    assert_valid_requests(fake_llm)


async def test_an_edit_while_a_step_awaits_approval(client, fake_llm, fake_mcp):
    fake_llm.load([{"json": {"steps": ["a"]}}, {"tool_calls": [EDIT]}, *AFTER])
    _, rid = await start_run(client, "q", loop="plan_execute")
    asked = await _asked(client, rid, 1)
    await _post(client, rid, "edit", prompt="別改")
    await wait_status(client, rid, "completed")
    await _approve(client, rid, asked, 409)
    assert _made(fake_mcp) == 0
    assert _text(fake_llm.requests[2]["messages"][-1]) == "別改"
    assert "別改" in _all_text(fake_llm.requests[3])
    assert_valid_requests(fake_llm)


# -- changing loops

async def test_from_a_plan_to_react(client, gated_llm):
    _, rid = await start_run(client, "q", loop="plan_execute")
    gated_llm.release_turn({"json": {"steps": ["a", "b"]}})
    gated_llm.release("甲的答案")
    await gated_llm.wait_called(3)
    await _post(client, rid, "stop")
    gated_llm.release_turn({"json": {"done": False}})
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", loop="react")
    await gated_llm.wait_called(4)
    [message] = gated_llm.requests[3]["messages"]
    assert "甲的答案" in _text(message) and gated_llm.requests[3]["tools"]
    gated_llm.release("done")
    assert (await wait_status(client, rid, "completed"))["result"] == "done"


async def test_from_react_to_a_plan(client, gated_llm):
    _, rid = await start_run(client, "q", loop="react")
    await gated_llm.wait_called(1)
    await _post(client, rid, "stop")
    gated_llm.release("一半")
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", loop="plan_execute")
    await gated_llm.wait_called(2)
    assert _asks_for(gated_llm.requests[1]) == "planner"
    assert "一半" in _all_text(gated_llm.requests[1])


# -- at random

async def _probe(seed, tools):
    """One plan run under random stops, edits, resumes, restarts and outages. Every request
    to the LLM is checked by PlannedLLM."""
    rnd = random.Random(seed)
    store, llm = InMemoryStateStore(), PlannedLLM()

    async def delay():
        await asyncio.sleep(rnd.random() * .004)

    llm.delay = delay

    def process():
        services = Services.assemble(L2Config(), store=store, tools=tools, llm=llm)
        committer = services.runs.committer
        committer._retry_delays, committer._probe_seconds = (.001,), .003
        return services

    services = process()
    sid = (await services.sessions.create())["session_id"]
    loop = rnd.choice(["plan_execute", None])
    rid = (await services.runs.create(sid, CreateRun(prompt="q", loop=loop)))["run_id"]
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
    said = stored.get("edits") or []
    assert stored["edits_applied"] == len(said) if said else True
    return stored, llm, said


async def test_at_random_no_text_is_lost(gateway, monkeypatch):
    monkeypatch.setattr(PlannedLLM, "complete", _routing_too(PlannedLLM.complete))
    for seed in range(20):
        stored, llm, said = await _probe(seed, gateway)
        assert stored["loop"] == "plan_execute" and stored["result"] == "完成", seed
        last = llm.requests[-1]
        assert _asks_for(last) == "replan", seed
        assert all(_all_text(last).count(text) == 1 for text in said), seed


def _routing_too(complete):
    async def answer(self, **kwargs):
        if "loop" in ((kwargs.get("output_schema") or {}).get("properties") or {}):
            await self.delay()
            return LLMResponse(content=[], stop_reason="end_turn", compacted=False,
                               context_tokens=1, model="x",
                               usage=Usage(input_tokens=1, output_tokens=1),
                               json={"loop": "plan_execute", "reason": "多步驟"})
        return await complete(self, **kwargs)

    return answer
