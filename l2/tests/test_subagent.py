"""Sub-agents: child runs inside the root's tools node, their events in the root's log (D9)."""

import asyncio
import contextlib
import random

import pytest

from agentloop.config import L2Config
from agentloop.events import _from_stored
from agentloop.llm.client import LLMError, LLMResponse, Usage
from agentloop.loop.state import OUTCOME_UNKNOWN, UNEXECUTED
from agentloop.loop.subagent import SPAWN, SubagentError
from agentloop.mcp.state_store import InMemoryStateStore, StateError, StateUnavailable
from agentloop.models import (
    ACTIVE_STATUSES, ApiError, ApprovalIn, CreateRun, EditIn, ResumeIn)
from agentloop.web.app import Services
from conftest import (
    all_events, assert_valid_history, assert_valid_requests, run_to_end, start_run, status,
    wait_event, wait_run_events, wait_status, wait_until)

SEARCH = ("l3__search", {"query": "x"})
EDIT = ("l3__code_edit", {"uri": "code://repo/app.py#f", "op": "replace", "new_code": "y"})
STOPPED = "子 agent 已隨主 run 停止"


def _calls(*calls):
    return {"tool_calls": [{"name": name, "input": args} for name, args in calls]}


def _spawn(task="查 A", **more):
    return SPAWN, {"task": task, **more}


# -- the brief's

async def test_subagent_events_in_parent_stream(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l2__spawn_subagent", "input": {"task": "查 A"}}]}, {"text": "A=1"}, {"text": "總結：1"}, {"text": "t"}])
    sid, rid = await start_run(client, "q", loop="react")
    events = await wait_run_events(client, rid, until="run.result")
    spawned = next(e for e in events if e["type"] == "subagent.spawned"); child = spawned["data"]["run_id"]
    assert any(e["run_id"] == child for e in events)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert next(e for e in events if e["type"] == "subagent.finished")["data"]["summary"] == "A=1"
    assert (await client.get(f"/runs/{rid}")).json()["children"][0]["run_id"] == child


async def test_subagent_cannot_see_approval_tools_or_spawn(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l2__spawn_subagent", "input": {"task": "x"}}]}, {"text": "c"}, {"text": "p"}, {"text": "t"}])
    await run_to_end(client, "q")
    child_tools = {t["name"] for t in fake_llm.requests[1]["tools"]}
    assert "l3__code_edit" not in child_tools and "l2__spawn_subagent" not in child_tools


# -- helpers

async def _children(client, rid):
    return (await client.get(f"/runs/{rid}")).json()["children"]


async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


def _results(llm, n):
    """[(text, is_error)] of the tool results that end the n-th request (0 the first)."""
    return [(b["content"], b["is_error"]) for b in llm.requests[n]["messages"][-1]["content"]
            if b["type"] == "tool_result"]


def _fast(services):
    committer = services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.001,), 0.01


async def _available_again(services):
    async def unavailable():
        return services.runs.committer.unavailable

    await wait_until(unavailable, lambda down: not down)


async def _ended_consistently(client, rid):
    """No child active; each one's last run.status in the log is what its record says."""
    events = await all_events(client, rid)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    for child in await _children(client, rid):
        assert child["status"] not in ACTIVE_STATUSES
        own = [e for e in events if e["run_id"] == child["run_id"]]
        assert own[-1]["type"] == "run.status"
        assert own[-1]["data"]["status"] == child["status"]
        about = [e["type"] for e in events if e["data"].get("run_id") == child["run_id"]]
        assert about == ["subagent.spawned", "subagent.finished"]
    return events


# -- what a child is

async def test_a_child_is_a_run_of_its_own(client, fake_llm, store):
    fake_llm.load([_calls(_spawn("查 A")), {**_calls(SEARCH), "text": "找找"}, {"text": "A=1"},
                   {"text": "done"}, {"text": "標題"}])
    sid, rid = await run_to_end(client, "q")
    [child] = await _children(client, rid)
    cid = child["run_id"]
    assert (child["parent_run_id"], child["session_id"]) == (rid, sid)
    assert (child["status"], child["pause_reason"], child["result"]) == ("completed", None, "A=1")
    assert (child["prompt"], child["loop"], child["thread_id"]) == ("查 A", "react", f"{cid}:0")
    assert child["loop_history"] == [{"loop": "react", "thread_id": f"{cid}:0"}]
    assert child["limits"]["steps"] == 20 and child["usage"]["steps"] == 3
    assert {c["thread_id"] for c in store._checkpoints.values()} == {f"{rid}:0", f"{cid}:0"}
    assert store._events.get(cid, []) == []
    assert fake_llm.requests[1]["messages"] == [{"role": "user", "content": "查 A"}]
    assert _results(fake_llm, 3) == [("A=1", False)]

    events = await _ended_consistently(client, rid)
    of_child = [e for e in events if e["run_id"] == cid]
    assert {"run.status", "tool.started", "tool.finished", "llm.token", "usage.updated",
            "progress"} == {e["type"] for e in of_child}
    types = [(e["type"], e["run_id"] == cid) for e in events]
    first, last = types.index(("run.status", True)), len(types) - types[::-1].index(
        ("run.status", True)) - 1
    assert types.index(("tool.started", False)) < types.index(("subagent.spawned", False)) < first
    assert types.index(("subagent.finished", False)) == last + 1
    spawned = next(e for e in events if e["type"] == "subagent.spawned")
    assert spawned["run_id"] == rid
    assert spawned["data"] == {"run_id": cid, "task": "查 A", "loop": "react"}


async def test_a_child_does_not_touch_the_session(client, fake_llm, store):
    fake_llm.load([_calls(_spawn()), {"text": "A=1"}, {"text": "done"}, {"text": "標題"}])
    sid, rid = await run_to_end(client, "q")
    session = (await client.get("/sessions")).json()[0]
    assert session["latest_run"]["run_id"] == rid and session["title"] == "標題"
    assert len(fake_llm.requests) == 4  # one title
    assert [m["content"] for m in (await client.get(f"/sessions/{sid}/messages")).json()] == ["q"]


async def test_a_child_can_plan(client, fake_llm):
    fake_llm.load([_calls(_spawn(loop="plan_execute")), {"json": {"steps": ["甲"]}},
                   {"text": "甲的結果"}, {"json": {"done": True, "answer": "全部"}},
                   {"text": "done"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    [child] = await _children(client, rid)
    assert (child["loop"], child["result"]) == ("plan_execute", "全部")
    assert SPAWN not in {t["name"] for t in fake_llm.requests[2]["tools"]}
    await _ended_consistently(client, rid)


async def test_a_plans_step_can_spawn(client, fake_llm):
    fake_llm.load([{"json": {"steps": ["甲"]}}, _calls(_spawn()), {"text": "A=1"},
                   {"text": "甲好了"}, {"json": {"done": True}}, {"text": "t"}])
    _, rid = await run_to_end(client, "q", loop="plan_execute")
    assert [c["result"] for c in await _children(client, rid)] == ["A=1"]


async def test_children_need_no_slot_and_run_in_order(client, fake_llm):
    client.services.runs._semaphore = asyncio.Semaphore(1)
    fake_llm.load([_calls(_spawn("一"), SEARCH, _spawn("二")), {"text": "1"}, {"text": "2"},
                   {"text": "done"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    results = _results(fake_llm, 3)
    assert results[0] == ("1", False) and results[2] == ("2", False)
    events = await _ended_consistently(client, rid)
    tasks = [e["data"].get("task", "end") for e in events if e["type"].startswith("subagent.")]
    assert tasks == ["一", "end", "二", "end"]


async def test_a_childs_events_are_live(client, gated_llm):
    _, rid = await start_run(client, "q")
    gated_llm.release_turn(_calls(_spawn()))
    gated_llm.release(tool_call=SEARCH)
    await gated_llm.wait_called(3)
    [child] = await _children(client, rid)
    assert child["status"] == "running"
    events = await all_events(client, child["run_id"])
    assert [e for e in events if e["type"] == "tool.finished"]
    gated_llm.release(text="A=1")
    gated_llm.release(text="done")
    await wait_status(client, rid, "completed")


async def test_a_long_answer_is_cut_in_the_summary_only(client, fake_llm):
    fake_llm.load([_calls(_spawn()), {"text": "x" * 30_000}, {"text": "done"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    finished = await wait_event(client, rid, "subagent.finished")
    assert finished["data"]["summary"] == "x" * 2000
    [(text, _)] = _results(fake_llm, 2)
    assert text.startswith("x" * 20_000) and len(text) < 20_100


# -- what a child may not do

@pytest.mark.parametrize("loop", ["react", "plan_execute"])
@pytest.mark.parametrize("call", [
    EDIT, (EDIT[0], {**EDIT[1], "dry_run": False}), (EDIT[0], {**EDIT[1], "dry_run": True}),
    (EDIT[0], {}), _spawn("更深"), ("l3__memory_write", {"scope": "s", "content": "c"}),
    ("l3__state_commit", {"commit_id": "c"})])
async def test_a_tool_a_child_may_not_use_is_refused(client, fake_llm, fake_mcp, loop, call):
    before = dict(fake_mcp.files)
    plan = loop == "plan_execute"
    fake_llm.load([
        _calls(_spawn(loop=loop)), *([{"json": {"steps": ["甲"]}}] if plan else []),
        _calls(call, SEARCH), {"text": "c"},
        *([{"json": {"done": True}}] if plan else []), {"text": "p"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    results = _results(fake_llm, 3 if plan else 2)
    assert results[0][1] and "NOT_FOUND" in results[0][0] and not results[1][1]
    types = [e["type"] for e in await all_events(client, rid)]
    assert "approval.requested" not in types
    assert not fake_mcp.calls(call[0].removeprefix("l3__")) and fake_mcp.files == before
    assert len(await _children(client, rid)) == 1


async def test_a_child_does_not_ask_about_the_tools_of_an_untrusted_server(
        client, fake_llm, fake_mcp, cfg):
    cfg.mcp_servers["l3"].trusted = False
    fake_llm.load([_calls(_spawn()), _calls(SEARCH), {"text": "c"}, {"text": "p"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    [(text, is_error)] = _results(fake_llm, 2)
    assert is_error and "NOT_FOUND" in text and not fake_mcp.calls("search")


async def test_the_parents_approvals_do_not_serve_its_child(client, fake_llm, fake_mcp):
    """The very call the user has approved for the parent, made by the child meanwhile."""
    name, args = EDIT[0], {**EDIT[1], "dry_run": False}
    edit = {"name": name, "input": args, "id": "same"}
    fake_llm.load([
        {"tool_calls": [{"name": SPAWN, "input": {"task": "x"}}, edit]},
        {"tool_calls": [edit]}, {"text": "c"}, {"text": "p"}, {"text": "t"}])
    _, rid = await start_run(client, "q")
    asked = await wait_event(client, rid, "approval.requested")
    await wait_status(client, rid, "awaiting_approval")
    assert await _children(client, rid) == []
    await _post(client, rid, f"approvals/{asked['data']['approval_id']}", decision="approve")
    await wait_status(client, rid, "completed")
    [(text, is_error)] = _results(fake_llm, 2)
    assert is_error and "NOT_FOUND" in text
    assert len(fake_mcp.edits) == 1
    child = (await _children(client, rid))[0]["run_id"]
    [made] = [e for e in await all_events(client, rid)
              if e["type"] == "tool.finished" and e["data"]["tool"] == name]
    assert made["run_id"] == rid != child


async def test_a_child_has_no_children(client, gated_llm):
    _, rid = await start_run(client, "q")
    gated_llm.release_turn(_calls(_spawn()))
    await gated_llm.wait_called(2)
    [child] = await _children(client, rid)
    for parent in (child["run_id"], "unknown"):
        with pytest.raises(SubagentError):
            await client.services.runs.run_child(parent, "x", "react")
    gated_llm.release(text="c")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    with pytest.raises(SubagentError):  # over
        await client.services.runs.run_child(rid, "x", "react")
    assert len(await _children(client, rid)) == 1


@pytest.mark.parametrize("args", [
    {}, {"task": ""}, {"task": "  "}, {"task": 1}, {"task": "x", "loop": "auto"},
    {"task": "x", "loop": "graph:reflexion"}, {"task": "x", "more": 1}])
async def test_bad_arguments_start_nothing(client, fake_llm, args):
    fake_llm.load([_calls((SPAWN, args)), {"text": "p"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    [(text, is_error)] = _results(fake_llm, 1)
    assert is_error and "INVALID_ARGUMENT" in text
    assert await _children(client, rid) == []


async def test_a_child_takes_no_request(client, gated_llm):
    _, rid = await start_run(client, "q")
    gated_llm.release_turn(_calls(_spawn()))
    await gated_llm.wait_called(2)
    cid = (await _children(client, rid))[0]["run_id"]

    async def refused():
        for action, body in (("stop", {}), ("resume", {}), ("edit", {"prompt": "x"}),
                             ("abort", {}), ("approvals/a", {"decision": "approve"})):
            await _post(client, cid, action, 409, **body)

    await refused()
    assert await status(client, cid) == "running"
    gated_llm.release(text="c")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    await refused()


# -- limits

async def test_a_child_at_its_step_limit_gives_what_it_has(client, fake_llm, cfg):
    cfg.subagents.max_steps = 2
    fake_llm.load([_calls(_spawn()), {**_calls(SEARCH), "text": "目前 A 大概是 1"},
                   {"text": "p"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    assert _results(fake_llm, 2) == [("已達步數上限\n\n目前 A 大概是 1", False)]
    [child] = await _children(client, rid)
    assert child["status"] == "completed" and child["usage"]["steps"] == 2
    events = await _ended_consistently(client, rid)
    [limit] = [e for e in events if e["type"] == "limit.reached"]
    assert (limit["run_id"], limit["data"]) == (child["run_id"], {"kind": "steps"})
    root = (await client.get(f"/runs/{rid}")).json()["run"]
    assert root["usage"]["steps"] == 3  # its own


async def test_a_childs_tokens_are_the_roots_too(client, fake_llm):
    used = {"usage": {"input_tokens": 10, "output_tokens": 5}}
    fake_llm.load([{**_calls(_spawn()), **used}, {**_calls(SEARCH), **used},
                   {"text": "c", **used}, {"text": "p", **used}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    assert (await _children(client, rid))[0]["usage"]["tokens"] == 30
    assert (await client.get(f"/runs/{rid}")).json()["run"]["usage"]["tokens"] == 60


@pytest.mark.parametrize("kind", ["tokens", "time"])
async def test_the_roots_limit_ends_the_child_then_pauses_the_root(client, gated_llm, kind):
    limits = {"tokens": 100} if kind == "tokens" else {"time_seconds": 60}
    _, rid = await start_run(client, "q", limits=limits)
    gated_llm.release_turn(_calls(_spawn(), _spawn("二")))
    await gated_llm.wait_called(2)
    if kind == "time":
        client.services.runs._runs[rid].usage._seconds += 100
    gated_llm.release_turn({**_calls(SEARCH), "text": "一半",
                            "usage": {"input_tokens": 60, "output_tokens": 60}
                            if kind == "tokens" else {"input_tokens": 1, "output_tokens": 1}})
    run = await wait_status(client, rid, "paused", reason=f"limit_{kind}")
    assert run["usage"]["steps"] == 2
    children = await _children(client, rid)
    assert [c["status"] for c in children] == ["completed", "completed"]
    assert children[0]["result"].endswith("\n\n一半")
    await _ended_consistently(client, rid)
    more = {"tokens": 1000} if kind == "tokens" else {"time_seconds": 1000}
    await _post(client, rid, "resume", limits=more)
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert_valid_requests(gated_llm)


# -- a child that fails

@pytest.mark.parametrize("failure, detail", [
    ("refusal", "refusal"), ("max_tokens", "output truncated (max_tokens)"), ("error", "壞了"), ("exception", "RuntimeError")])
async def test_a_failed_child_does_not_end_its_parent(
        client, gated_llm, monkeypatch, failure, detail):
    complete = gated_llm.complete

    async def failing(**kwargs):
        if len(gated_llm.requests) == 1:
            gated_llm.requests.append({"messages": kwargs["messages"]})
            if failure == "error":
                raise LLMError("壞了")
            if failure == "exception":
                raise RuntimeError("bug")
            gated_llm._answer.load([{"text": "一半", "stop_reason": failure}])
            return await gated_llm._answer.complete(**kwargs)
        return await complete(**kwargs)

    monkeypatch.setattr(gated_llm, "complete", failing)
    _, rid = await start_run(client, "q")
    gated_llm.release_turn(_calls(_spawn()))
    gated_llm.release(text="p")
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "p"
    [(text, is_error)] = _results(gated_llm, 2)
    assert is_error and text.startswith("子 agent 失敗") and detail in text
    [child] = await _children(client, rid)
    assert child["status"] == "failed" and detail in child["detail"]
    await _ended_consistently(client, rid)


# -- stopping, editing and aborting the parent

async def _with_child_at_work(client, llm, *calls):
    """A run whose child waits for its second turn, after a search with a text."""
    _, rid = await start_run(client, "q")
    llm.release_turn(_calls(*calls))
    llm.release_turn({**_calls(SEARCH), "text": "一半"})
    await llm.wait_called(3)
    return rid


async def test_a_stop_ends_the_child_after_its_step(client, gated_llm, fake_mcp):
    rid = await _with_child_at_work(client, gated_llm, SEARCH, _spawn(), _spawn("二"))
    assert (await _post(client, rid, "stop"))["status"] == "pausing"
    assert (await _children(client, rid))[0]["status"] == "running"
    gated_llm.release_turn({**_calls(SEARCH), "text": "再一點"})
    await wait_status(client, rid, "paused", reason="user_stop")
    [child] = await _children(client, rid)  # the second was not started
    assert child["status"] == "aborted" and child["usage"]["steps"] == 3
    await _ended_consistently(client, rid)
    assert len(fake_mcp.calls("search")) == 2

    await _post(client, rid, "resume")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert _results(gated_llm, 3)[1:] == [(f"{STOPPED}\n\n再一點", True), (STOPPED, True)]
    assert len(fake_mcp.calls("search")) == 2 and len(await _children(client, rid)) == 1
    assert_valid_requests(gated_llm)


async def test_an_edit_ends_the_child_and_goes_on(client, gated_llm):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await _post(client, rid, "edit", prompt="改查 B")
    gated_llm.release(text="A=1")
    await gated_llm.wait_called(4)
    assert _results(gated_llm, 3) == [(f"{STOPPED}\n\nA=1", True)]
    assert gated_llm.requests[3]["messages"][-1]["content"][-1]["text"] == "改查 B"
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert (await _children(client, rid))[0]["status"] == "aborted"
    assert_valid_requests(gated_llm)


async def test_an_abort_deletes_the_childs_thread_too(client, gated_llm, store):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await _post(client, rid, "stop")
    gated_llm.release(text="A=1")
    await wait_status(client, rid, "paused")
    assert len({c["thread_id"] for c in store._checkpoints.values()}) == 2
    await _post(client, rid, "abort")
    assert not store._checkpoints and not store._writes
    assert (await _children(client, rid))[0]["status"] == "aborted"


async def test_a_childs_thread_an_abort_could_not_delete(
        client, gated_llm, store, monkeypatch, restart):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await _post(client, rid, "stop")
    gated_llm.release(text="A=1")
    await wait_status(client, rid, "paused")
    delete = store.thread_delete

    async def not_the_childs(thread_id):
        if not thread_id.startswith(rid):
            raise StateUnavailable("down")
        await delete(thread_id)

    monkeypatch.setattr(store, "thread_delete", not_the_childs)
    await _post(client, rid, "abort")
    assert store._checkpoints
    monkeypatch.setattr(store, "thread_delete", delete)
    client = await restart(client)
    await client.services.runs.wait_idle()
    assert not store._checkpoints


# -- a restart

async def test_a_restart_aborts_the_child_and_the_resume_starts_another(
        client, gated_llm, restart):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    client = await restart(client)
    run = await wait_status(client, rid, "paused", reason="server_restart")
    assert run["usage"]["tokens"] == 4  # the child's too
    [child] = await _children(client, rid)
    assert (child["status"], child["pause_reason"]) == ("aborted", None)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(4)
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert [c["status"] for c in await _children(client, rid)] == ["aborted", "completed"]
    assert_valid_requests(gated_llm)


async def test_recovering_leaves_a_child_at_work(client, gated_llm):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await client.services.runs.recover()
    assert (await _children(client, rid))[0]["status"] == "running"
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")


# -- outages and refusals

class _Failing:
    """Fails the store's nth commit of those counted (0 the first), and the tries after it
    until over()."""

    def __init__(self, store, counted, n, error=None):
        self._commit, self._counted, self._n, self._error = store.commit, counted, n, error
        self.down = self.hit = False
        store.commit = self.commit

    async def commit(self, commit_id, run_id, **kwargs):
        if not self.hit and self._counted(run_id, kwargs):
            self._n -= 1
            if self._n < 0:
                self.hit = True
                if self._error is not None:
                    raise self._error
                self.down = True
        if self.down:
            raise StateUnavailable("down")
        return await self._commit(commit_id, run_id, **kwargs)

    def over(self):
        self.down = False


def _of_child(rid):
    """Whether a commit is a child's: under its id, or its events in the root's log."""
    return lambda run_id, kwargs: run_id != rid or any(
        "_run_id" in ev["data"] for ev in kwargs["events"])


@pytest.mark.parametrize("flapping", [False, True])
@pytest.mark.parametrize("n", range(10))  # two of each: running, three steps, the end
async def test_an_outage_during_a_child(client, gated_llm, store, n, flapping):
    _fast(client.services)
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    failing = _Failing(store, _of_child(rid), n)
    for turn in (_calls(_spawn()), _calls(SEARCH), {"text": "A=1"}):
        gated_llm.release_turn(turn)

    async with asyncio.timeout(5):
        while not client.services.runs.committer.unavailable:
            await asyncio.sleep(0)  # flapping: it is over with the first commit just kept
    if not flapping:
        await wait_status(client, rid, "paused", reason="state_unavailable")
        await client.services.runs.wait_idle()
        overlaid = (await client.get(f"/runs/{rid}")).json()["children"]
        assert all(c["status"] not in ACTIVE_STATUSES for c in overlaid)
    failing.over()
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    await _available_again(client.services)
    await _ended_consistently(client, rid)
    assert set(client.services.runs._runs) == {rid}

    while not gated_llm._released.empty():
        gated_llm._released.get_nowait()
    await _post(client, rid, "resume")
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert (await _children(client, rid))[-1]["result"] == "A=1"
    assert_valid_requests(gated_llm)


@pytest.mark.parametrize("n", range(6))
async def test_a_refused_commit_fails_the_child_only(client, gated_llm, store, n):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    failing = _Failing(store, _of_child(rid), n, StateError("TOO_LARGE", "too large"))
    gated_llm.release_turn(_calls(_spawn()))
    if n >= 2:  # else it does not get to its first turn
        gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    assert failing.hit
    [child] = await _children(client, rid)
    assert (child["status"], child["detail"]) == ("failed", "state too large")
    await _ended_consistently(client, rid)


@pytest.mark.parametrize("whose", ["child", "root"])
async def test_a_kept_commit_refused_leaves_no_child_active(client, gated_llm, store, whose):
    _fast(client.services)
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    commit, state = store.commit, {"down": True, "refuse": 1}

    async def commits(commit_id, run_id, **kwargs):
        if state["down"]:
            raise StateUnavailable("down")
        if state["refuse"] and (run_id == rid) == (whose == "root"):
            state["refuse"] -= 1
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    gated_llm.release(text="A=1")
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    state["down"] = False
    await _available_again(client.services)
    [child] = await _children(client, rid)
    assert child["status"] not in ACTIVE_STATUSES
    assert await status(client, rid) == ("failed" if whose == "root" else "paused")
    assert set(client.services.runs._runs) == (set() if whose == "root" else {rid})
    await _ended_consistently(client, rid)


async def test_a_refused_stop_while_a_child_works(client, gated_llm, store):
    """The stop's commit is kept, then refused: the run is given up with its child at work."""
    _fast(client.services)
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    commit, state = store.commit, {"down": True, "refuse": 1}

    async def commits(commit_id, run_id, **kwargs):
        if state["down"]:
            raise StateUnavailable("down")
        if state["refuse"]:
            state["refuse"] -= 1
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    await _post(client, rid, "stop")
    state["down"] = False

    async def stored():
        return await store.run_get(rid)

    await wait_until(stored, lambda run: run["status"] == "failed")
    await _available_again(client.services)
    await _ended_consistently(client, rid)
    assert (await _children(client, rid))[0]["status"] == "aborted"
    assert not client.services.runs._runs
    assert client.services.runs._semaphore._value == 4


# -- an outage that breaks off the root's tools node

async def _approved_edit_then_spawn(client, llm):
    """A run about to be given the approval of its edit, which a spawn follows."""
    _fast(client.services)
    _, rid = await start_run(client, "q")
    llm.release_turn(_calls((EDIT[0], {**EDIT[1], "dry_run": False}), _spawn()))
    asked = await wait_event(client, rid, "approval.requested")
    await wait_status(client, rid, "awaiting_approval")

    async def approve():
        await _post(client, rid, f"approvals/{asked['data']['approval_id']}", decision="approve")

    return rid, approve


def _down_from(store, name, first):
    """The store is down from the first call of name that first(*args) holds for. Returns
    what brings it back."""
    originals = {n: getattr(store, n) for n in ("commit", "run_create", "checkpoint_get")}
    state = {"down": False, "over": False}

    def failing(n):
        async def call(*args, **kwargs):
            if n == name and not state["over"] and first(*args):
                state["down"] = True
            if state["down"]:
                raise StateUnavailable("down")
            return await originals[n](*args, **kwargs)
        return call

    for n in originals:
        setattr(store, n, failing(n))
    return lambda: state.update(down=False, over=True)


@pytest.mark.parametrize("where", ["commit", "run_create", "checkpoint_get"])
async def test_an_edit_applied_before_an_outage_in_a_child_may_have_run(
        client, gated_llm, fake_mcp, store, where):
    rid, approve = await _approved_edit_then_spawn(client, gated_llm)
    back = _down_from(store, where, {
        "commit": lambda commit_id, run_id: run_id != rid, "run_create": lambda run: True,
        "checkpoint_get": lambda thread_id, *_: not thread_id.startswith(rid)}[where])
    await approve()
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    assert len(fake_mcp.edits) == 1
    back()
    await _available_again(client.services)
    await _post(client, rid, "resume", edit_prompt="改做 B")
    await gated_llm.wait_called(2)
    assert _results(gated_llm, 1) == [(OUTCOME_UNKNOWN, True)] * 2
    gated_llm.release(text="p")
    assert not (await wait_status(client, rid, "completed"))["cut_off"]


async def test_an_outage_at_the_commit_of_the_tools_keeps_their_results(
        client, gated_llm, fake_mcp, store):
    rid, approve = await _approved_edit_then_spawn(client, gated_llm)
    commit, state = store.commit, {"down": False, "over": False}

    async def commits(commit_id, run_id, **kwargs):
        if kwargs.get("writes") and run_id == rid and fake_mcp.edits:
            state["down"] = not state["over"]
        if state["down"]:
            raise StateUnavailable("down")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    gated_llm.release(text="A=1")
    await approve()
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    state.update(down=False, over=True)
    await _available_again(client.services)
    await _post(client, rid, "resume", edit_prompt="改做 B")
    await gated_llm.wait_called(3)
    results = _results(gated_llm, 2)
    assert not results[0][1] and results[1] == ("A=1", False)
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")


@pytest.mark.parametrize("name", ["run_create", "checkpoint_get"])
async def test_a_blip_is_tried_again(client, gated_llm, store, name):
    _fast(client.services)
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    call, state = getattr(store, name), {"blips": 0}

    async def once(*args):
        if not state["blips"] and (name == "run_create" or not args[0].startswith(rid)):
            state["blips"] += 1
            raise StateUnavailable("a blip")
        return await call(*args)

    setattr(store, name, once)
    gated_llm.release_turn(_calls(_spawn()))
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_event(client, rid, "run.result")
    assert state["blips"] == 1
    assert [c["result"] for c in await _children(client, rid)] == ["A=1"]


async def test_the_children_of_a_run_are_listed_during_an_outage(client, gated_llm, store):
    _fast(client.services)
    _, rid = await start_run(client, "q")
    gated_llm.release_turn(_calls(_spawn("一"), _spawn("二")))
    gated_llm.release(text="1")
    await gated_llm.wait_called(3)
    before = await _children(client, rid)
    get = store.run_get

    async def down(*args):
        raise StateUnavailable("down")

    store.run_get = down
    during = await _children(client, rid)
    store.run_get = get
    assert [(c["run_id"], c["status"], c["result"] if "result" in c else None) for c in during] == [
        (before[0]["run_id"], "completed", "1"), (before[1]["run_id"], "running", None)]


async def test_a_stream_begun_while_the_childs_end_is_kept(client, gated_llm, store):
    """The child's record says it is over, its last events are still to be sent."""
    _fast(client.services)
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    commit, state = store.commit, {"down": False, "over": False}

    async def commits(commit_id, run_id, **kwargs):
        if any(ev["data"].get("status") == "completed" for ev in kwargs["events"]):
            state["down"] = not state["over"]
        if state["down"]:
            raise StateUnavailable("down")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    gated_llm.release(text="A=1")
    await wait_status(client, rid, "paused", reason="state_unavailable")
    await client.services.runs.wait_idle()
    assert (await store.run_get(cid))["status"] == "completed"
    stream = asyncio.create_task(_all_of(client.services.events, cid))
    await asyncio.sleep(.05)
    assert not stream.done()
    state.update(down=False, over=True)
    assert (await stream)[-1]["data"]["status"] == "completed"
    assert await _all_of(client.services.events, cid) == await all_events(client, cid)


# -- the end of a child is in the root's log after a restart (P36)

@pytest.mark.parametrize("root", ["running", "awaiting_approval", "paused"])
@pytest.mark.parametrize("lost", ["running", "completed", "failed", "spawned"])
async def test_a_recovery_writes_the_ends_that_are_missing(
        services_factory, client_for, store, root, lost):
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": root, "prompt": "q", "loop": "react"})
    child = {"session_id": sid, "parent_run_id": rid, "prompt": "查 A", "loop": "react",
             "status": "running" if lost == "spawned" else lost}
    if lost == "completed":
        child["result"] = "A=" + "1" * 3000
    if lost == "failed":
        child["detail"] = "refusal"
    cid = await store.run_create(child)
    done = await store.run_create({**child, "status": "completed", "result": "B"})

    async def log(type, **data):
        await store.commit(str(random.random()), rid, events=[{"type": type, "ts": "t", "data": data}])

    await log("subagent.spawned", run_id=done, task="B", loop="react")
    await log("run.status", _run_id=done, status="completed", pause_reason=None)
    await log("subagent.finished", run_id=done, summary="B")
    if lost != "spawned":
        await log("subagent.spawned", run_id=cid, task="查 A", loop="react")
        await log("run.status", _run_id=cid, status="running", pause_reason=None)
    client = client_for(services_factory(store))
    await client.services.runs.recover()
    events = await _ended_consistently(client, rid)
    [finished] = [e for e in events if e["type"] == "subagent.finished" and e["data"]["run_id"] == cid]
    status_ = [e for e in events if e["run_id"] == cid][-1]["data"]
    assert (status_["status"], finished["data"]["summary"]) == {
        "completed": ("completed", "A=" + "1" * 1998), "failed": ("failed", "子 agent 失敗：refusal")
    }.get(lost, ("aborted", STOPPED))
    await client.services.runs.recover()
    again = client_for(services_factory(store))
    await again.services.runs.recover()
    assert await all_events(client, rid) == events


@pytest.mark.parametrize("first", ["root", "child"])
async def test_a_recovery_keeps_to_an_end_the_log_has(services_factory, client_for, store, first):
    """The child's own last commit was refused, and its process ended before the next."""
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "paused", "prompt": "q", "loop": "react"})
    cid = await store.run_create({"session_id": sid, "status": "running", "parent_run_id": rid,
                                  "prompt": "x", "loop": "react"})
    await store.commit("c", rid, events=[{"type": t, "ts": "t", "data": d} for t, d in (
        ("subagent.spawned", {"run_id": cid, "task": "x", "loop": "react"}),
        ("run.status", {"_run_id": cid, "status": "failed", "pause_reason": None, "detail": "壞了"}),
        ("subagent.finished", {"run_id": cid, "summary": "子 agent 失敗：壞了"}))])
    client = client_for(services_factory(store))
    if first == "child":  # a request to it comes before the recovery
        await _post(client, cid, "stop", 409)
    await client.services.runs.recover()
    assert len(await _ended_consistently(client, rid)) == 3
    assert (await store.run_get(cid))["detail"] == "壞了"


async def test_an_end_that_is_refused_is_written_the_next_time(services_factory, client_for, store):
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "paused", "prompt": "q", "loop": "react"})
    first, second = [await store.run_create(
        {"session_id": sid, "status": "running", "parent_run_id": rid, "prompt": x, "loop": "react"})
        for x in "ab"]
    commit, state = store.commit, {"refuse": True}

    async def commits(commit_id, run_id, **kwargs):
        if state["refuse"] and any(ev["data"].get("_run_id") == first for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    client = client_for(services_factory(store))
    await client.services.runs.recover()
    assert {e["data"]["run_id"] for e in await all_events(client, rid) if e["run_id"] == rid} == {second}
    state["refuse"] = False
    await client.services.runs.recover()
    await _ended_consistently(client, rid)


async def test_writing_an_end_late_leaves_the_child_at_work_alone(
        client, gated_llm, store, services_factory, client_for):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    old = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    commit, state = store.commit, {"refuse": True}

    async def commits(commit_id, run_id, **kwargs):
        if state["refuse"] and any(ev["data"].get("_run_id") == old for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    client = client_for(services_factory(store))
    await _post(client, rid, "resume")
    await gated_llm.wait_called(4)
    state["refuse"] = False
    await client.services.runs.recover()
    assert [c["status"] for c in await _children(client, rid)] == ["aborted", "running"]
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    await _ended_consistently(client, rid)


async def test_an_end_written_late_is_not_that_of_a_child_being_created(
        client, gated_llm, store, services_factory, client_for):
    """Its record is in the store, the answer with its id still on the way."""
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    old = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    commit, create, state = store.commit, store.run_create, {"refuse": True}
    created, go_on = asyncio.Event(), asyncio.Event()

    async def commits(commit_id, run_id, **kwargs):
        if state["refuse"] and any(ev["data"].get("_run_id") == old for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    async def creates(fields):
        run_id = await create(fields)
        created.set()
        await go_on.wait()
        return run_id

    store.commit, store.run_create = commits, creates
    client = client_for(services_factory(store))
    await _post(client, rid, "resume")
    async with asyncio.timeout(5):
        await created.wait()
    state["refuse"] = False
    await client.services.runs.recover()
    go_on.set()
    await gated_llm.wait_called(4)
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")
    await _ended_consistently(client, rid)


async def test_a_stream_begun_before_the_end_of_a_left_over_child_is_written(
        client, gated_llm, store, services_factory, client_for):
    """Its record says aborted already, the events that say so are kept in an outage."""
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    commit, state = store.commit, {"down": True}

    async def commits(commit_id, run_id, **kwargs):
        if state["down"] and any(ev["data"].get("_run_id") == cid for ev in kwargs["events"]):
            raise StateUnavailable("down")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    services = services_factory(store)
    _fast(services)
    client = client_for(services)
    await services.runs.recover()
    assert (await store.run_get(cid))["status"] == "aborted"
    stream = asyncio.create_task(_all_of(services.events, cid))
    await asyncio.sleep(.05)
    assert not stream.done()
    state["down"] = False
    assert (await stream)[-1]["data"]["status"] == "aborted"
    await _available_again(services)
    await _ended_consistently(client, rid)


async def test_a_stream_ends_if_the_end_of_a_left_over_child_is_refused(
        client, gated_llm, store, services_factory):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    commit = store.commit

    async def commits(commit_id, run_id, **kwargs):
        if any(ev["data"].get("_run_id") == cid for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    services = services_factory(store)
    await services.runs.recover()
    assert await _all_of(services.events, cid)  # it does not wait for what may never come


async def test_an_open_stream_ends_if_the_end_of_the_child_is_refused(
        client, gated_llm, store):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    commit = store.commit

    async def commits(commit_id, run_id, **kwargs):
        if any(ev["data"].get("_run_id") == cid for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    stream = asyncio.create_task(_all_of(client.services.events, cid))
    of_root = asyncio.create_task(_all_of(client.services.events, rid))
    await asyncio.sleep(.05)
    store.commit = commits
    gated_llm.release(text="A=1")
    gated_llm.release(text="p")
    events = await stream
    assert events and all(ev["run_id"] == cid for ev in events)
    await wait_status(client, rid, "completed")
    assert not of_root.done()
    of_root.cancel()


async def test_an_open_stream_ends_if_the_end_of_a_left_over_child_is_refused(
        client, gated_llm, store, services_factory):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    commit = store.commit

    async def commits(commit_id, run_id, **kwargs):
        if any(ev["data"].get("_run_id") == cid for ev in kwargs["events"]):
            raise StateError("TOO_LARGE", "too large")
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    services = services_factory(store)
    stream = asyncio.create_task(_all_of(services.events, cid))
    await asyncio.sleep(.05)
    await services.runs.recover()
    assert await stream


async def test_an_open_stream_of_a_child_ends_with_the_root(app_services, store):
    """The end of the child was kept, and refused later: the root has failed with it."""
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "running"})
    cid = await store.run_create({"session_id": sid, "status": "running", "parent_run_id": rid})
    hub = app_services.events
    hub.child_started(rid, cid)
    stream = asyncio.create_task(_all_of(hub, cid))
    await asyncio.sleep(.02)
    hub.finish(rid)
    assert await stream == []


async def test_a_left_over_child_is_not_said_to_run(
        client, gated_llm, store, services_factory, client_for):
    """In an outage before its end could be stored."""
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await client.services.shutdown()
    services = services_factory(store)
    client = client_for(services)
    get, read = store.run_get, store.events_read

    async def down(*args):
        raise StateUnavailable("down")

    store.events_read = down
    await services.runs.recover()
    store.run_get = down
    reply = await client.get(f"/runs/{rid}")
    store.run_get, store.events_read = get, read
    assert reply.status_code == 503
    await services.runs.recover()
    store.run_get = down
    reply = await client.get(f"/runs/{rid}")
    store.run_get = get
    assert [c["status"] for c in reply.json()["children"]] == ["aborted"]


@pytest.mark.parametrize("known", [True, False])
async def test_the_children_of_an_earlier_process_during_an_outage(
        client, gated_llm, store, services_factory, client_for, known):
    """They are listed if this process has read which there are; else there is no answer."""
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    await client.services.shutdown()
    services = services_factory(store)
    client = client_for(services)
    list_, get = store.run_list, store.run_get

    async def down(*args):
        raise StateUnavailable("down")

    async def lists(session_id=None, status=None):
        if session_id is not None:
            raise StateUnavailable("down")
        return await list_(session_id, status)

    if not known:
        store.run_list = lists
    await services.runs.recover()
    store.run_get = down
    reply = await client.get(f"/runs/{rid}")
    store.run_get, store.run_list = get, list_
    if known:
        assert [(c["run_id"], c["status"]) for c in reply.json()["children"]] == [(cid, "aborted")]
    else:
        assert reply.status_code == 503


async def test_a_child_left_active_by_a_root_that_is_over(services_factory, store):
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "failed"})
    cid = await store.run_create({"session_id": sid, "status": "running", "parent_run_id": rid})
    await services_factory(store).runs.recover()
    assert (await store.run_get(cid))["status"] == "aborted"


async def test_a_crash_between_the_two_commits_of_a_childs_end(client, gated_llm, store, restart):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    commit, reached = store.commit, asyncio.Event()

    async def commits(commit_id, run_id, **kwargs):
        if run_id == rid and (await store.run_get(cid))["status"] == "completed":
            reached.set()
            await asyncio.Event().wait()
        return await commit(commit_id, run_id, **kwargs)

    store.commit = commits
    gated_llm.release(text="A=1")
    async with asyncio.timeout(5):
        await reached.wait()
    store.commit = commit
    client = await restart(client)
    events = await _ended_consistently(client, rid)
    assert events[-1]["data"] == {"run_id": cid, "summary": "A=1"}


async def test_the_ends_are_written_by_a_request_before_the_recovery(
        client, gated_llm, store, services_factory, client_for):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await client.services.shutdown()
    client = client_for(services_factory(store))
    await _post(client, rid, "abort")
    events = await _ended_consistently(client, rid)
    await client.services.runs.recover()
    assert await all_events(client, rid) == events


async def test_an_outage_while_the_ends_are_written(
        client, gated_llm, store, services_factory, client_for):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    await client.services.shutdown()
    services = services_factory(store)
    _fast(services)
    services.runs.recover_seconds = .01
    client = client_for(services)
    read, state = store.events_read, {"down": True}

    async def reads(*args):
        if state["down"]:
            raise StateUnavailable("down")
        return await read(*args)

    store.events_read, store.fail_commits = reads, True
    await services.runs.recover()
    await asyncio.sleep(.05)
    store.fail_commits = False
    await asyncio.sleep(.05)
    state["down"] = False
    async with asyncio.timeout(5):
        await services.runs._recovery
    await _available_again(services)
    await _ended_consistently(client, rid)


async def test_a_spawn_where_none_may_be_started_is_not_sent_on(gateway, fake_llm, monkeypatch):
    """Whatever a gateway might make of the name."""
    from agentloop.loop.deps import LoopDeps
    from agentloop.loop.react import build_react
    from agentloop.loop.state import first_input

    async def call(name, args, *, claim=None):
        raise AssertionError(f"sent: {name}")

    async def nothing(*args):
        return None

    monkeypatch.setattr(gateway, "call", call)
    fake_llm.load([_calls(_spawn()), {"text": "ok"}])
    deps = LoopDeps(llm=fake_llm, tools=gateway, emit=nothing, system="s", limits_check=nothing)
    await build_react(deps).compile().ainvoke(first_input("q"))
    [(text, is_error)] = _results(fake_llm, 1)
    assert is_error and "NOT_FOUND" in text


# -- the child's stream

async def _all_of(hub, run_id, after=0):
    async with asyncio.timeout(5):
        return [ev async for ev in hub.subscribe(run_id, after)]


async def test_a_childs_stream_ends_with_it(client, gated_llm, restart):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    cid = (await _children(client, rid))[0]["run_id"]
    hub = client.services.events
    live = asyncio.create_task(_all_of(hub, cid))
    await asyncio.sleep(0.05)
    assert not live.done()
    gated_llm.release(text="A=1")
    events = [ev for ev in await live if ev["seq"] is not None]
    assert events == await all_events(client, cid)
    assert events[-1]["data"]["status"] == "completed"
    assert [ev for ev in await _all_of(hub, cid)] == events
    assert await _all_of(hub, cid, events[-1]["seq"]) == []
    gated_llm.release(text="p")
    await wait_status(client, rid, "completed")


async def test_the_stream_of_a_child_a_restart_ended(client, gated_llm, restart):
    rid = await _with_child_at_work(client, gated_llm, _spawn())
    client = await restart(client)
    cid = (await _children(client, rid))[0]["run_id"]
    assert await _all_of(client.services.events, cid) == await all_events(client, cid)


# -- at random

class _Tools:
    """A gateway whose code_edit needs approval. A child's calls carry child=True."""

    def __init__(self, rnd):
        self._rnd, self.wrong, self.approved, self.ran = rnd, [], set(), set()

    def tools(self, for_subagent=False):
        schema = {"type": "object"}
        return [{"name": f"l3__{tool}", "server": "l3", "tool": tool, "description": "",
                 "input_schema": schema, "approval": approval}
                for tool, approval in (("search", "never"), ("code_edit", "unless_dry_run"))
                if not for_subagent or approval == "never"]

    def needs_approval(self, name, args):
        return name == "l3__code_edit" and args.get("dry_run") is not True

    async def refresh(self):
        pass

    def retry_now(self):
        pass

    def status(self):
        return {}

    def missing(self, name):
        return {"text": f"錯誤 NOT_FOUND: {name}", "is_error": True,
                "error": {"code": "NOT_FOUND", "message": name, "hint": ""}}

    async def call_raw(self, server, tool, args):
        if args.get("child"):
            self.wrong.append(("a child's dry run", args))
        return {"diff": "d", "files": ["p"], "base_hashes": {"p": "hash"}, "truncated": False}

    async def call(self, name, args, *, claim=None):
        await asyncio.sleep(self._rnd.random() * .002)
        if name not in ("l3__search", "l3__code_edit"):
            return self.missing(name)
        if claim is not None:
            args = await claim()
        if name == "l3__code_edit" and (args.get("child") or args["n"] not in self.approved):
            self.wrong.append(("an edit nobody approved", args))
        self.ran.add(args["n"])
        await asyncio.sleep(self._rnd.random() * .002)
        return {"text": "r", "is_error": False, "error": None}


class _Model:
    """Spawns, searches and edits; as a child it names what it may not use, and fails."""

    def __init__(self, rnd, gateway):
        self._rnd, self._gateway, self._made, self.tired = rnd, gateway, 0, False

    def _check(self, messages):
        assert_valid_history(messages)
        blocks = [b for m in messages if isinstance(m["content"], list) for b in m["content"]]
        calls = {b["id"]: b["input"] for b in blocks if b["type"] == "tool_use"}
        for b in blocks:
            if b["type"] == "tool_result" and b["content"] == UNEXECUTED:
                if calls[b["tool_use_id"]].get("n") in self._gateway.ran:
                    self._gateway.wrong.append(("told not to have run", calls[b["tool_use_id"]]))

    async def complete(self, *, messages, tools, output_schema=None, **_):
        self._check(messages)
        rnd = self._rnd
        await asyncio.sleep(rnd.random() * .002)
        usage = Usage(input_tokens=1, output_tokens=1)
        if output_schema is not None:
            return LLMResponse(
                content=[], stop_reason="end_turn", compacted=False,
                context_tokens=1, model="x", usage=usage,
                json={"steps": ["a", "b"]} if "steps" in output_schema["properties"]
                else {"done": True})
        names = {t["name"] for t in tools}
        child = bool(names) and SPAWN not in names
        if child and rnd.random() < .08:
            raise rnd.choice([LLMError("no"), RuntimeError("bug")])
        content = []
        if names and not self.tired and rnd.random() < (.6 if child else .85):
            for _ in range(rnd.choice([1, 1, 2, 3])):
                self._made += 1
                name = rnd.choice(["l3__search", "l3__code_edit", SPAWN, SPAWN])
                args = {"n": self._made, "uri": "code://r/p#f", "child": child}
                if name == SPAWN:
                    args = {"task": rnd.choice(["t", "t", "t", " "]),
                            "loop": rnd.choice(["react", "plan_execute"])}
                content.append({"type": "tool_use", "id": f"tu{self._made}", "name": name,
                                "input": args})
        return LLMResponse(
            content=content or [{"type": "text", "text": "answer"}],
            stop_reason="tool_use" if content else "end_turn", compacted=False,
            context_tokens=1, model="x",
            usage=usage)


class _Store(InMemoryStateStore):
    """Slow; down for a while at times; a commit's answer can be lost, or the commit refused:
    not one that has been taken already, nor one with nothing in it but a few fields."""

    def __init__(self, rnd, refusals):
        super().__init__()
        self._rnd, self._refusals, self.calm = rnd, refusals, False
        self.refused_ends: set[str] = set()  # children an event of whose end was refused

    def _note_refused(self, events):
        for data in (ev["data"] for ev in events):
            if "summary" in data:  # subagent.finished
                self.refused_ends.add(data["run_id"])
            elif "_run_id" in data and data.get("status") in ("completed", "failed", "aborted"):
                self.refused_ends.add(data["_run_id"])

    async def commit(self, commit_id, run_id, **kwargs):
        await asyncio.sleep(self._rnd.random() * .001)
        holds = kwargs.get("events") or kwargs.get("checkpoint") or kwargs.get("writes")
        # Nor the few small events a recovery adds, which come without fields.
        if (holds and kwargs.get("run_fields") and commit_id not in self._commits and not self.calm
                and self._rnd.random() < self._refusals):
            self._note_refused(kwargs.get("events") or ())
            raise StateError("TOO_LARGE", "too large")
        seqs = await super().commit(commit_id, run_id, **kwargs)
        if not self.calm and self._rnd.random() < .02:
            raise StateUnavailable("the answer is lost")
        return seqs


    async def _read(self, read, *args):
        if self.fail_commits or not self.calm and self._rnd.random() < .01:
            raise StateUnavailable("a blip")
        return await read(*args)

    async def run_create(self, run):
        return await self._read(super().run_create, run)

    async def checkpoint_get(self, *args):
        return await self._read(super().checkpoint_get, *args)


async def _probe(seed):
    """Two runs under random requests, restarts, outages and refusals. How many children."""
    rnd = random.Random(seed)
    restarts, refusals = seed % 2 == 1, .02 if seed % 3 == 2 else 0
    store = _Store(rnd, refusals)
    tools = _Tools(rnd)
    llm = _Model(rnd, tools)
    published: dict[tuple, dict] = {}

    def process():
        services = Services.assemble(
            L2Config(max_concurrent_runs=1, subagents={"max_steps": 4}),
            store=store, tools=tools, llm=llm)
        _fast(services)
        services.runs.recover_seconds = .01
        publish = services.events.publish

        def noted(root, ev):
            if ev["seq"] is not None:
                assert (root, ev["seq"]) not in published
                published[root, ev["seq"]] = ev
            publish(root, ev)

        services.events.publish = noted
        return services

    services = process()
    rids = []
    for loop in ("react", "plan_execute"):
        sid = (await services.sessions.create())["session_id"]
        store.calm = True
        rids.append((await services.runs.create(sid, CreateRun(prompt="q", loop=loop)))["run_id"])
        store.calm = False

    async def approve(rid, id, decision):
        for ev in store._events[rid]:
            if ev["type"] == "approval.requested" and ev["data"]["approval_id"] == id:
                if decision == "approve":
                    tools.approved.add(ev["data"]["args"]["n"])
        await services.runs.approve(rid, id, ApprovalIn(decision=decision))

    async def request():
        runs, rid = services.runs, rnd.choice(rids)
        kind = rnd.choice(["decide"] * 4 + ["stop", "edit", "resume", "resume"])
        try:
            if kind == "decide":
                run = await store.run_get(rid)
                for id in [i for i, s in (run.get("approvals") or {}).items() if s == "pending"]:
                    await approve(rid, id, rnd.choice(["approve", "approve", "reject"]))
            elif kind == "stop":
                await runs.stop(rid)
            elif kind == "edit":
                await runs.edit(rid, EditIn(prompt="more"))
            else:
                await runs.resume(rid, ResumeIn(edit_prompt=rnd.choice([None, "more"])))
        except ApiError as error:
            assert error.status in (409, 503)
        except StateError as error:
            assert error.code in ("TOO_LARGE", "UNAVAILABLE")

    async def no_child_without_its_root():
        """A child in the store is active only while its root is under way, or its end is one of
        the commits to be sent after an outage."""
        if services.runs.committer.unavailable:
            return
        for run in await store.run_list(None, list(ACTIVE_STATUSES)):
            recovery = services.runs._recovery
            if run["parent_run_id"] is not None and (recovery is None or recovery.done()):
                root = await store.run_get(run["parent_run_id"])
                live = services.runs._runs.get(root["run_id"])
                assert live is not None and live.task is not None
                assert not live.task.done()

    for _ in range(30):
        store.fail_commits = rnd.random() < .08
        if restarts and rnd.random() < .06:
            await services.shutdown()
            services = process()
            await services.runs.recover()
        await asyncio.gather(*[request() for _ in range(rnd.choice([1, 2]))])
        await asyncio.sleep(rnd.random() * .008)
        await no_child_without_its_root()

    llm.tired, store.calm, store.fail_commits = True, True, False
    async with asyncio.timeout(10):
        for rid in rids:
            while (run := await store.run_get(rid))["status"] not in ("completed", "failed"):
                with contextlib.suppress(ApiError):
                    if run["status"] == "awaiting_approval":
                        for id in [i for i, s in run["approvals"].items() if s == "pending"]:
                            await approve(rid, id, "approve")
                    elif run["status"] == "paused":
                        await services.runs.resume(rid, ResumeIn())
                    elif rid not in services.runs._runs:  # its recovery was refused
                        await services.runs.recover()
                await asyncio.sleep(.002)
            assert run["status"] == "completed" or refusals, run["detail"]
        while services.runs.committer.unavailable:
            await asyncio.sleep(.002)
    await services.runs.wait_idle()
    assert services.runs._semaphore._value == 1 and not services.runs._runs
    await services.runs.recover()  # the summaries an earlier process did not get to
    await services.runs.wait_idle()
    await services.shutdown()
    assert tools.wrong == []
    for rid in rids:
        run = await store.run_get(rid)
        kept = await store.memory_list(
            f"session:{run['session_id']}", metadata_filter={"source": "result"})
        assert [m["content"] for m in kept] == (
            [run["result"]] if run["status"] == "completed" else [])

    children = [r for r in await store.run_list() if r["parent_run_id"] is not None]
    assert {c["parent_run_id"] for c in children} <= set(rids)
    assert all(c["status"] in ("completed", "failed", "aborted") for c in children)
    assert not any(store._events.get(c["run_id"]) for c in children)
    for rid in rids:
        log = [_from_stored(rid, record) for record in store._events[rid]]
        assert [ev["seq"] for ev in log] == list(range(1, len(log) + 1))
        sent = {seq: ev for (root, seq), ev in published.items() if root == rid}
        for ev in log:  # a process that ends may have stored what it had no time to publish
            assert sent.get(ev["seq"], ev if restarts else None) == ev
        assert sent.keys() <= {ev["seq"] for ev in log}
        ids = {c["run_id"] for c in children if c["parent_run_id"] == rid}
        assert {ev["run_id"] for ev in log} <= {rid, *ids}
        for child in children:
            if child["run_id"] in ids:
                own = [ev for ev in log if ev["run_id"] == child["run_id"]
                       and ev["type"] == "run.status"]
                about = [ev["type"] for ev in log if ev["data"].get("run_id") == child["run_id"]]
                said = own[-1]["data"]["status"] if own else None
                if child["run_id"] in store.refused_ends and (
                        said in (None, *ACTIVE_STATUSES) or "subagent.finished" not in about):
                    # Its end was refused, more than once: it is missing in the log, but the
                    # child is over all the same, and its root was not held up by it.
                    assert child["status"] not in ACTIVE_STATUSES
                    assert (await store.run_get(rid))["status"] in ("completed", "failed")
                    assert about.count("subagent.finished") <= 1
                    continue
                assert said == child["status"]
                assert about.count("subagent.finished") == 1
                if not refusals:
                    assert about == ["subagent.spawned", "subagent.finished"]
    return len(children)


async def test_at_random_no_child_is_left_and_the_log_is_whole():
    made = [await _probe(seed) for seed in range(24)]
    assert sum(made) > 20  # else this shows nothing
