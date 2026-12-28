"""Stopping, resuming, editing and aborting runs, their limits, and recovery after a restart."""

import asyncio

import pytest

from agentloop.loop.react import build_react
from agentloop.loop.state import OUTCOME_UNKNOWN, UNEXECUTED, append_only
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import EditIn, ResumeIn
from conftest import (
    all_events, assert_valid_requests, start_run, status, wait_event, wait_status, wait_until)

SEARCH = {"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}
EDIT_ARGS = {"uri": "code://repo/app.py#f", "op": "replace", "dry_run": False}
CODE_EDIT = {"tool_calls": [{"name": "l3__code_edit", "input": EDIT_ARGS}]}


# -- the brief's

async def test_stop_running_then_resume(client, gated_llm):          # gated_llm：每次 LLM 呼叫都等測試放行
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1); assert (await client.post(f"/runs/{rid}/stop")).status_code == 200
    assert await status(client, rid) == "pausing"
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await wait_status(client, rid, "paused", reason="user_stop")
    await client.post(f"/runs/{rid}/resume", json={}); gated_llm.release(text="done")
    await wait_status(client, rid, "completed")


async def test_stop_queued_goes_paused(client, full_semaphore):
    sid, rid = await start_run(client, "q")
    await client.post(f"/runs/{rid}/stop"); assert await status(client, rid) == "paused"


async def test_abort_only_paused(client, gated_llm):
    sid, rid = await start_run(client, "q")
    assert (await client.post(f"/runs/{rid}/abort")).status_code == 409
    await client.post(f"/runs/{rid}/stop"); gated_llm.release(text="x"); await wait_status(client, rid, "paused")
    assert (await client.post(f"/runs/{rid}/abort")).status_code == 200 and await status(client, rid) == "aborted"


async def test_step_limit_pauses_and_resume_with_new_limit(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": str(i)}}]} for i in range(5)] + [{"text": "ok"}])
    sid, rid = await start_run(client, "q", limits={"steps": 2})
    await wait_status(client, rid, "paused", reason="limit_steps")
    assert any(e["type"] == "limit.reached" for e in await all_events(client, rid))
    await client.post(f"/runs/{rid}/resume", json={"limits": {"steps": 100}}); await wait_status(client, rid, "completed")


async def test_edit_applies_after_step(client, gated_llm):
    sid, rid = await start_run(client, "q"); await gated_llm.wait_called(1)
    await client.post(f"/runs/{rid}/edit", json={"prompt": "改成只看 docs"})
    assert (await client.get(f"/runs/{rid}")).json()["run"]["pause_reason"] == "edit_pending"
    gated_llm.release(tool_call=("l3__search", {"query": "x"})); await gated_llm.wait_called(2)
    assert gated_llm.requests[1]["messages"][-1]["content"][-1]["text"] == "改成只看 docs"


async def test_refusal_pauses_llm_error(client, fake_llm):
    fake_llm.load([{"stop_reason": "refusal"}])
    sid, rid = await start_run(client, "q"); await wait_status(client, rid, "paused", reason="llm_error")


async def test_recover_marks_server_restart(services_factory, store):
    sid = await store.session_create({}); rid = await store.run_create({"session_id": sid, "status": "running"})
    await services_factory(store).runs.recover()
    assert (await store.run_get(rid))["pause_reason"] == "server_restart"


async def test_state_unavailable_pauses_and_blocks_new_runs(client, fake_llm, store):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "ok"}])
    sid, rid = await start_run(client, "q"); store.fail_commits = True
    await wait_status(client, rid, "paused", reason="state_unavailable")          # 從 L2 記憶體中的狀態讀
    sid2 = (await client.post("/sessions")).json()["session_id"]
    assert (await client.post(f"/sessions/{sid2}/runs", json={"prompt": "x"})).status_code == 503
    store.fail_commits = False
    await wait_until(lambda: store.run_get(rid), lambda r: r["pause_reason"] == "state_unavailable", timeout=8)   # 恢復後補送


# -- helpers

async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


async def _codes(client, rid, action, **body):
    """The status codes of two of the same request at once."""
    replies = await asyncio.gather(
        *[client.post(f"/runs/{rid}/{action}", json=body) for _ in range(2)])
    return sorted(r.status_code for r in replies)


async def _statuses(client, rid):
    return [(e["data"]["status"], e["data"]["pause_reason"])
            for e in await all_events(client, rid) if e["type"] == "run.status"]


async def _data(client, rid, type):
    return [e["data"] for e in await all_events(client, rid) if e["type"] == type]


async def _stopped_in_first_turn(client, llm, turn):
    """A run stopped while the LLM gave its first turn."""
    sid, rid = await start_run(client, "q")
    await llm.wait_called(1)
    await _post(client, rid, "stop")
    llm.release_turn(turn)
    await wait_status(client, rid, "paused", reason="user_stop")
    return sid, rid


async def _completes(client, llm, rid, text="done"):
    llm.release(text=text)
    run = await wait_status(client, rid, "completed")
    assert run["result"] == text
    assert_valid_requests(llm)
    return run


def _fast(services):
    committer = services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.01,), 0.05


async def _recovered(services):
    async def unavailable():
        return services.runs.committer.unavailable

    await wait_until(unavailable, lambda down: not down)


def _texts(message):
    if isinstance(message["content"], str):
        return [message["content"]]
    return [b["text"] for b in message["content"] if b["type"] == "text"]


def _results(message):
    return [b for b in message["content"] if b["type"] == "tool_result"]


# -- which status takes which request

async def test_requests_a_status_does_not_take_are_409(client, gated_llm):
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "resume", 409)
    await _post(client, rid, "stop")
    for action in ("stop", "resume", "abort"):
        await _post(client, rid, action, 409)  # pausing
    gated_llm.release(tool_call=("l3__search", {"query": "x"}))
    await wait_status(client, rid, "paused")
    await _post(client, rid, "stop", 409)
    await _post(client, rid, "edit", 409, prompt="x")
    await _post(client, rid, "resume")
    await _completes(client, gated_llm, rid)
    for action, body in (("stop", {}), ("resume", {}), ("abort", {}), ("edit", {"prompt": "x"})):
        await _post(client, rid, action, 409, **body)


async def test_requests_for_an_unknown_run_are_404(client):
    for action, body in (("stop", {}), ("resume", {}), ("abort", {}), ("edit", {"prompt": "x"})):
        await _post(client, "nope", action, 404, **body)


async def test_a_queued_run_takes_no_edit(client, full_semaphore):
    _, rid = await start_run(client, "q")
    await _post(client, rid, "edit", 409, prompt="x")


async def test_double_clicks_give_one_success(client, gated_llm):
    """Decision 7."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    assert await _codes(client, rid, "stop") == [200, 409]
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    assert await _codes(client, rid, "resume") == [200, 409]
    await gated_llm.wait_called(2)
    await _post(client, rid, "stop")
    gated_llm.release(text="x")
    await wait_status(client, rid, "paused")
    assert await _codes(client, rid, "abort") == [200, 409]


# -- stop and resume

async def test_stop_before_the_tools_then_resume_runs_them_once(client, gated_llm, fake_mcp):
    """Decision 6: the calls still to run are run by the resume."""
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    assert fake_mcp.calls("search") == []
    reply = await _post(client, rid, "resume")
    assert reply == {"run_id": rid, "status": "running", "pause_reason": None}
    run = await _completes(client, gated_llm, rid)
    assert len(fake_mcp.calls("search")) == 1 and run["usage"]["steps"] == 3
    assert not _results(gated_llm.requests[1]["messages"][-1])[0]["is_error"]
    assert await _statuses(client, rid) == [
        ("queued", None), ("running", None), ("pausing", "user_stop"), ("paused", "user_stop"),
        ("running", None), ("completed", None)]


async def test_stop_before_the_tools_then_resume_with_an_edit(client, gated_llm, fake_mcp):
    """Decision 6: the calls not run are answered as such, before the new text."""
    turn = {"tool_calls": [{"name": "l3__search", "input": {"query": q}} for q in "ab"]}
    sid, rid = await _stopped_in_first_turn(client, gated_llm, turn)
    await _post(client, rid, "resume", edit_prompt="別查了")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]["content"]
    assert last == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": UNEXECUTED, "is_error": True},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": UNEXECUTED, "is_error": True},
        {"type": "text", "text": "別查了"}]
    assert UNEXECUTED == "使用者修改了指示，工具未執行"
    await _completes(client, gated_llm, rid)
    assert fake_mcp.calls("search") == []
    messages = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [(m["content"], m["message_kind"]) for m in messages] == [
        ("q", "prompt"), ("別查了", "resume_edit")]


async def test_stop_at_the_final_answer_then_resume_completes(client, gated_llm):
    _, rid = await _stopped_in_first_turn(client, gated_llm, {"text": "答案"})
    await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    assert run["result"] == "答案" and run["usage"]["steps"] == 1


async def test_stop_at_the_final_answer_then_resume_with_an_edit(client, gated_llm):
    """Decisions 4 and 5: the old answer does not end the run again."""
    _, rid = await _stopped_in_first_turn(client, gated_llm, {"text": "答案"})
    await _post(client, rid, "resume", edit_prompt="再短一點")
    await gated_llm.wait_called(2)
    messages = gated_llm.requests[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert _texts(messages[-1]) == ["再短一點"]
    await _completes(client, gated_llm, rid, "短")


async def test_an_edit_whose_next_turn_is_empty_does_not_give_the_old_answer(client, gated_llm):
    _, rid = await _stopped_in_first_turn(client, gated_llm, {"text": "答案"})
    await _post(client, rid, "resume", edit_prompt="再來")
    gated_llm.release_turn({})
    assert (await wait_status(client, rid, "completed"))["result"] == ""


async def test_stop_while_a_tool_runs(client, gated_llm, fake_mcp):
    _, rid = await start_run(client, "q")
    started, go = asyncio.Event(), asyncio.Event()

    async def stall():
        started.set()
        await go.wait()

    fake_mcp.stall = stall
    gated_llm.release_turn(SEARCH)
    await started.wait()
    await _post(client, rid, "stop")
    go.set()
    await wait_status(client, rid, "paused", reason="user_stop")
    await _post(client, rid, "resume", edit_prompt="然後呢")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert [r["is_error"] for r in _results(last)] == [False] and _texts(last) == ["然後呢"]
    await _completes(client, gated_llm, rid)
    assert len(fake_mcp.calls("search")) == 1


# -- resume with nothing in the thread (decision 3)

async def test_a_run_stopped_while_queued_starts_on_resume(client, gated_llm, full_semaphore):
    _, rid = await start_run(client, "q")
    await _post(client, rid, "stop")
    client.services.runs._semaphore.release()
    await _post(client, rid, "resume")
    await gated_llm.wait_called(1)
    assert gated_llm.requests[0]["messages"] == [{"role": "user", "content": "q"}]
    await _completes(client, gated_llm, rid)


async def test_a_run_stopped_while_queued_starts_with_the_edit(client, gated_llm, full_semaphore):
    _, rid = await start_run(client, "q")
    await _post(client, rid, "stop")
    client.services.runs._semaphore.release()
    await _post(client, rid, "resume", edit_prompt="而且要快")
    await gated_llm.wait_called(1)
    [message] = gated_llm.requests[0]["messages"]
    assert message["role"] == "user" and _texts(message) == ["q", "而且要快"]
    await _completes(client, gated_llm, rid)


async def test_a_resumed_run_waits_for_a_free_slot(client, gated_llm, full_semaphore):
    _, rid = await start_run(client, "q")
    await _post(client, rid, "stop")
    assert (await _post(client, rid, "resume"))["status"] == "queued"
    await _post(client, rid, "stop")
    assert (await _post(client, rid, "resume"))["status"] == "queued"
    client.services.runs._semaphore.release()
    await _completes(client, gated_llm, rid)
    assert len([s for s, _ in await _statuses(client, rid) if s == "running"]) == 1
    await client.services.runs.wait_idle()
    assert client.services.runs._semaphore._value == 1


async def test_a_restart_during_the_first_llm_call(client, gated_llm, restart):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    client = await restart(client)
    await wait_status(client, rid, "paused", reason="server_restart")
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert gated_llm.requests[1]["messages"] == [{"role": "user", "content": "q"}]
    await _completes(client, gated_llm, rid)


# -- edit

def test_a_user_message_joins_the_one_before_it():
    first, more = {"role": "user", "content": "a"}, {"role": "user", "content": "b"}
    old = [first]
    assert append_only(old, [more]) == [{"role": "user", "content": [
        {"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}]
    assert old == [{"role": "user", "content": "a"}]
    answer = {"role": "assistant", "content": "c"}
    assert append_only([first, answer], [more]) == [first, answer, more]


async def test_edit_racing_the_final_answer_goes_on(client, gated_llm):
    """Decision 5."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "edit", prompt="不對，看 docs")
    gated_llm.release(text="答案")
    await gated_llm.wait_called(2)
    messages = gated_llm.requests[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert _texts(messages[-1]) == ["不對，看 docs"]
    await _completes(client, gated_llm, rid, "新答案")
    assert await _statuses(client, rid) == [
        ("queued", None), ("running", None), ("pausing", "edit_pending"), ("running", None),
        ("completed", None)]


async def test_edit_before_the_tools_leaves_them_unrun(client, gated_llm, fake_mcp):
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "edit", prompt="別查")
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert [r["content"] for r in _results(last)] == [UNEXECUTED] and _texts(last) == ["別查"]
    await _completes(client, gated_llm, rid)
    assert fake_mcp.calls("search") == []
    messages = (await client.get(f"/sessions/{sid}/messages")).json()
    assert [m["message_kind"] for m in messages] == ["prompt", "edit"]


async def test_two_edits_are_applied_in_order(client, gated_llm):
    """Decision 7."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "edit", prompt="一")
    await _post(client, rid, "edit", prompt="二")
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]["messages"][-1]) == ["一", "二"]
    await _post(client, rid, "edit", prompt="三")  # what is in the thread is not added again
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(3)
    assert _texts(gated_llm.requests[2]["messages"][-1]) == ["三"]
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume")
    await gated_llm.wait_called(4)
    assert _texts(gated_llm.requests[3]["messages"][-1]) == []
    await _completes(client, gated_llm, rid)


async def test_stop_while_an_edit_is_pending_keeps_it_for_the_resume(client, gated_llm):
    """Decision 8."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "edit", prompt="一")
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused", reason="user_stop")
    await _post(client, rid, "resume", edit_prompt="二")
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]["messages"][-1]) == ["一", "二"]
    gated_llm.release_turn(SEARCH)  # and only once
    await gated_llm.wait_called(3)
    assert _texts(gated_llm.requests[2]["messages"][-1]) == []
    await _completes(client, gated_llm, rid)


async def test_an_edit_after_a_stop_goes_on(client, gated_llm):
    """An edit is taken while pausing, whatever for: the last request counts."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "stop")
    await _post(client, rid, "edit", prompt="一")
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    await _completes(client, gated_llm, rid)


async def test_a_pending_edit_survives_a_restart(client, gated_llm, restart):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(2)
    await _post(client, rid, "edit", prompt="一")
    client = await restart(client)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(3)
    last = gated_llm.requests[2]["messages"][-1]
    assert _texts(last) == ["一"] and len(_results(last)) == 1
    await _completes(client, gated_llm, rid)


async def test_an_edit_memory_would_not_take_is_reported(client, gated_llm, store):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    store.fail_memory_write = True
    await _post(client, rid, "edit", prompt="一")
    gated_llm.release(text="x")
    await gated_llm.wait_called(2)
    await _post(client, rid, "stop")
    gated_llm.release(text="y")
    await wait_status(client, rid, "paused")
    await _post(client, rid, "resume", edit_prompt="二")
    await _completes(client, gated_llm, rid)
    assert await _data(client, rid, "memory.error") == [
        {"user_message_lost": True, "message_kind": "edit"},
        {"user_message_lost": True, "message_kind": "resume_edit"}]


class _HeldCommit:
    """The first commit when() holds for waits for release()."""

    def __init__(self, store, when):
        self._real, self._when = store.commit, when
        self.reached, self._go = asyncio.Event(), asyncio.Event()
        self.release = self._go.set
        store.commit = self._commit

    async def _commit(self, commit_id, run_id, **kwargs):
        if not self.reached.is_set() and self._when(kwargs):
            self.reached.set()
            await self._go.wait()
        return await self._real(commit_id, run_id, **kwargs)


@pytest.mark.parametrize("action,body", [("stop", {}), ("edit", {"prompt": "晚了"})])
async def test_a_request_during_the_completed_commit_is_409(client, fake_llm, store, action, body):
    fake_llm.load([{"text": "答案"}, {"text": "t"}])
    held = _HeldCommit(store, lambda k: (k["run_fields"] or {}).get("status") == "completed")
    _, rid = await start_run(client, "q")
    await held.reached.wait()
    request = asyncio.create_task(client.post(f"/runs/{rid}/{action}", json=body))
    await asyncio.sleep(0.05)
    held.release()
    assert (await request).status_code == 409
    assert (await store.run_get(rid))["status"] == "completed"


def _final_step(kwargs):
    return any(e["type"] == "llm.token" for e in kwargs["events"])


async def test_stop_during_the_commit_of_the_final_step(client, fake_llm, store):
    fake_llm.load([{"text": "答案"}, {"text": "t"}])
    held = _HeldCommit(store, _final_step)
    _, rid = await start_run(client, "q")
    await held.reached.wait()
    request = asyncio.create_task(client.post(f"/runs/{rid}/stop"))
    await asyncio.sleep(0.05)
    held.release()
    assert (await request).status_code == 200
    await wait_status(client, rid, "paused", reason="user_stop")
    await _post(client, rid, "resume")
    assert (await wait_status(client, rid, "completed"))["result"] == "答案"


async def test_edit_during_the_commit_of_the_final_step(client, fake_llm, store):
    fake_llm.load([{"text": "答案"}, {"text": "新"}, {"text": "t"}])
    held = _HeldCommit(store, _final_step)
    _, rid = await start_run(client, "q")
    await held.reached.wait()
    request = asyncio.create_task(client.post(f"/runs/{rid}/edit", json={"prompt": "改"}))
    await asyncio.sleep(0.05)
    held.release()
    assert (await request).status_code == 200
    assert (await wait_status(client, rid, "completed"))["result"] == "新"
    assert _texts(fake_llm.requests[1]["messages"][-1]) == ["改"]
    assert_valid_requests(fake_llm)


# -- approvals (decision 9)

async def _awaiting(client, llm, turn=CODE_EDIT):
    sid, rid = await start_run(client, "q")
    await llm.wait_called(1)
    llm.release_turn(turn)
    await wait_status(client, rid, "awaiting_approval")
    [requested] = await _data(client, rid, "approval.requested")
    return rid, requested["approval_id"]


async def test_stop_while_awaiting_approval_then_resume_asks_again(client, gated_llm, fake_mcp):
    rid, approval_id = await _awaiting(client, gated_llm)
    assert (await _post(client, rid, "stop"))["status"] == "paused"
    run = await wait_status(client, rid, "paused", reason="user_stop")
    assert run["pending_approvals"] == 0
    assert await _data(client, rid, "approval.resolved") == [
        {"approval_id": approval_id, "run_id": rid, "decision": "void", "by": "system"}]
    await _post(client, rid, "resume")
    await wait_event(client, rid, "approval.requested", nth=2)
    run = await wait_status(client, rid, "awaiting_approval")
    assert run["pending_approvals"] == 1 and fake_mcp.calls("code_edit", dry_run=False) == []


async def test_edit_while_awaiting_approval(client, gated_llm, fake_mcp):
    turn = {"tool_calls": SEARCH["tool_calls"] + CODE_EDIT["tool_calls"]}
    rid, approval_id = await _awaiting(client, gated_llm, turn)
    await _post(client, rid, "edit", prompt="不要改檔案")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert [r["content"] for r in _results(last)] == [UNEXECUTED] * 2
    assert _texts(last) == ["不要改檔案"]
    assert [d["approval_id"] for d in await _data(client, rid, "approval.resolved")] == [approval_id]
    run = await _completes(client, gated_llm, rid)
    assert run["pending_approvals"] == 0
    assert fake_mcp.calls("code_edit", dry_run=False) == fake_mcp.calls("search") == []


async def test_stop_while_awaiting_approval_then_resume_with_an_edit(client, gated_llm, fake_mcp):
    rid, _ = await _awaiting(client, gated_llm)
    await _post(client, rid, "stop")
    await _post(client, rid, "resume", edit_prompt="不要改")
    await _completes(client, gated_llm, rid)
    assert fake_mcp.calls("code_edit", dry_run=False) == []


async def test_stop_before_an_approval_is_asked_for(client, gated_llm):
    _, rid = await _stopped_in_first_turn(client, gated_llm, CODE_EDIT)
    assert await _data(client, rid, "approval.requested") == []
    await _post(client, rid, "resume")
    await wait_status(client, rid, "awaiting_approval")


async def test_a_restart_voids_the_approvals(client, gated_llm, fake_mcp, restart):
    rid, approval_id = await _awaiting(client, gated_llm)
    client = await restart(client)
    run = await wait_status(client, rid, "paused", reason="server_restart")
    assert run["pending_approvals"] == 0
    assert await _data(client, rid, "approval.resolved") == [
        {"approval_id": approval_id, "run_id": rid, "decision": "void", "by": "system"}]
    await _post(client, rid, "resume")
    await wait_status(client, rid, "awaiting_approval")
    await _post(client, rid, "edit", prompt="算了")
    await _completes(client, gated_llm, rid)
    assert fake_mcp.calls("code_edit", dry_run=False) == []


# -- LLM errors (decision 1)

async def test_an_llm_error_is_retried_by_the_resume(client, fake_llm, fake_mcp):
    fake_llm.load([SEARCH, {"stop_reason": "refusal"}])
    _, rid = await start_run(client, "q")
    run = await wait_status(client, rid, "paused", reason="llm_error")
    assert run["usage"]["steps"] == 2
    assert (await _data(client, rid, "run.status"))[-1] == {
        "status": "paused", "pause_reason": "llm_error", "detail": "refusal"}
    fake_llm.load([{"stop_reason": "schema_enforcement_failed"}])
    await _post(client, rid, "resume")
    await wait_until(lambda: _data(client, rid, "run.status"),
                     lambda d: d[-1].get("detail") == "the output did not match the schema")
    await wait_status(client, rid, "paused", reason="llm_error")
    fake_llm.load([{"text": "ok"}, {"text": "t"}])
    await _post(client, rid, "resume")
    run = await wait_status(client, rid, "completed")
    assert run["usage"]["steps"] == 3 and len(fake_mcp.calls("search")) == 1
    first, second, third = (r["messages"] for r in fake_llm.requests[1:4])
    assert first == second == third
    assert_valid_requests(fake_llm)


async def test_an_llm_error_keeps_a_pending_edit(client, gated_llm):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await _post(client, rid, "edit", prompt="改")
    gated_llm.release_turn({"stop_reason": "refusal"})
    await wait_status(client, rid, "paused", reason="llm_error")
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]["messages"][-1]) == ["q", "改"]
    await _completes(client, gated_llm, rid)


# -- limits (decision 10)

async def test_resume_merges_limits_and_pauses_again_when_still_over(client, fake_llm, cfg):
    fake_llm.load([SEARCH])
    _, rid = await start_run(client, "q", limits={"steps": 2})
    await wait_status(client, rid, "paused", reason="limit_steps")
    await _post(client, rid, "resume", limits={"tokens": 1000})
    await wait_event(client, rid, "limit.reached", nth=2)
    run = await wait_status(client, rid, "paused", reason="limit_steps")
    assert run["limits"] == {"steps": 2, "tokens": 1000, "time_seconds": cfg.limits.time_seconds}
    assert run["usage"]["steps"] == 2 and len(fake_llm.requests) == 1


async def test_an_edit_at_a_limit_joins_the_tool_results(client, fake_llm):
    fake_llm.load([SEARCH])
    _, rid = await start_run(client, "q", limits={"steps": 2})
    await wait_status(client, rid, "paused", reason="limit_steps")
    fake_llm.load([{"text": "ok"}, {"text": "t"}])
    await _post(client, rid, "resume", limits={"steps": 9}, edit_prompt="接著")
    await wait_status(client, rid, "completed")
    last = fake_llm.requests[1]["messages"][-1]
    assert len(_results(last)) == 1 and _texts(last) == ["接著"]
    assert_valid_requests(fake_llm)


async def test_token_and_time_limits(client, fake_llm, store):
    fake_llm.load([{**SEARCH, "usage": {"input_tokens": 90, "output_tokens": 20}}])
    _, rid = await start_run(client, "q", limits={"tokens": 100})
    await wait_status(client, rid, "paused", reason="limit_tokens")
    assert await _data(client, rid, "limit.reached") == [{"kind": "tokens"}]
    client.services.runs._runs[rid].usage._seconds = 50.0
    await _post(client, rid, "resume", limits={"tokens": 1000, "time_seconds": 50})
    await wait_status(client, rid, "paused", reason="limit_time")


@pytest.mark.parametrize("request_with", [{}, {"json": {}}, {"json": None}])
async def test_resume_needs_no_body(client, fake_llm, request_with):
    fake_llm.load([SEARCH])
    _, rid = await start_run(client, "q", limits={"steps": 1})
    before = await wait_status(client, rid, "paused", reason="limit_steps")
    r = await client.post(f"/runs/{rid}/resume", **request_with)
    assert r.status_code == 200, r.text
    # The limit is a total: without a higher one the run pauses again at once.
    run = await wait_status(client, rid, "paused", reason="limit_steps")
    assert run["usage"]["steps"] == before["usage"]["steps"] and len(fake_llm.requests) == 1
    assert [d["status"] for d in await _data(client, rid, "run.status")][-3:] == [
        "paused", "running", "paused"]


async def test_the_409_names_the_active_run(client, gated_llm, restart):
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)

    async def refused(client):
        r = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
        assert r.status_code == 409
        return r.json()["detail"]

    assert await refused(client) == f"the session has an active run: {rid} (running)"
    await _post(client, rid, "stop")
    assert "(pausing)" in await refused(client)
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    assert await refused(client) == f"the session has an active run: {rid} (paused)"


async def test_what_is_read_from_the_cache_is_not_counted(client, fake_llm):
    """Of the tokens. What is written to it is, and the size of the context has all of it."""
    used = {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100_000,
            "cache_creation_input_tokens": 200}
    fake_llm.load([{**SEARCH, "usage": used}, {**SEARCH, "usage": used}])
    _, rid = await start_run(client, "q", limits={"tokens": 430})
    run = await wait_status(client, rid, "paused", reason="limit_tokens")
    assert run["usage"]["tokens"] == 430 and run["usage"]["steps"] == 4
    assert run["usage"].keys() == {"steps", "tokens", "time_seconds"}


async def test_only_running_counts_as_time(client, gated_llm, restart):
    """Decision 13, and the usage goes on from the record after a restart."""
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await asyncio.sleep(0.2)
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    first = (await wait_status(client, rid, "paused"))["usage"]
    assert 0.2 <= first["time_seconds"] < 0.6
    await asyncio.sleep(0.5)
    client = await restart(client)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    await asyncio.sleep(0.1)
    last = (await _completes(client, gated_llm, rid))["usage"]
    assert 0.1 <= last["time_seconds"] - first["time_seconds"] < 0.45
    assert (first["steps"], first["tokens"]) == (1, 2)
    assert (last["steps"], last["tokens"]) == (3, 4)


# -- another loop (D13), and abort (decision 11)

async def test_resume_with_another_loop_takes_a_new_thread(client, gated_llm, store):
    client.services.loops.register("other", "loop", build_react)
    sid, rid = await _stopped_in_first_turn(
        client, gated_llm, {"text": "查到一半", **SEARCH})
    await _post(client, rid, "resume", loop="other", edit_prompt="換個方法")
    await gated_llm.wait_called(2)
    [message] = gated_llm.requests[1]["messages"]
    text = "".join(_texts(message))
    assert message["role"] == "user" and all(t in text for t in ("q", "換個方法", "查到一半"))
    run = await _completes(client, gated_llm, rid)
    assert (run["loop"], run["thread_id"]) == ("other", f"{rid}:1")
    assert run["loop_history"] == [{"loop": "react", "thread_id": f"{rid}:0"},
                                   {"loop": "other", "thread_id": f"{rid}:1"}]
    assert await _data(client, rid, "loop.selected") == [
        {"loop": "react", "reason": "使用者指定"}, {"loop": "other", "reason": "使用者指定"}]


async def test_resume_with_the_same_loop_stays_in_the_thread(client, gated_llm):
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    await _post(client, rid, "resume", loop="react")
    run = await _completes(client, gated_llm, rid)
    assert run["thread_id"] == f"{rid}:0" and len(gated_llm.requests[1]["messages"]) == 3


async def test_resume_with_an_unknown_loop_is_422(client, gated_llm):
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    await _post(client, rid, "resume", 422, loop="nope", edit_prompt="x")
    run = await wait_status(client, rid, "paused", reason="user_stop")
    assert run.get("edits", []) == []


async def test_abort_deletes_every_thread_after_a_restart_too(client, gated_llm, store, restart):
    client.services.loops.register("other", "loop", build_react)
    sid, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    await _post(client, rid, "resume", loop="other")
    await gated_llm.wait_called(2)
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(3)
    client = await restart(client)
    for n in (0, 1):
        assert await store.checkpoint_list(f"{rid}:{n}")
    published = []
    client.services.events.publish_session = published.append
    busy = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert busy.status_code == 409
    assert await _post(client, rid, "abort") == {
        "run_id": rid, "status": "aborted", "pause_reason": None}
    for n in (0, 1):
        assert await store.checkpoint_list(f"{rid}:{n}") == []
    assert published[-1]["latest_run"]["status"] == "aborted"
    assert rid not in client.services.runs._runs
    assert rid not in client.services.events.cached_runs()
    again = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert again.status_code == 201


async def test_abort_during_an_outage_is_done_once_it_is_over(client, gated_llm, store):
    _fast(client.services)
    sid, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    store.fail_commits = True
    assert (await _post(client, rid, "abort"))["status"] == "aborted"
    assert await status(client, rid) == "aborted"
    assert await store.checkpoint_list(f"{rid}:0")
    store.fail_commits = False
    await _recovered(client.services)
    assert (await store.run_get(rid))["status"] == "aborted"
    assert await store.checkpoint_list(f"{rid}:0") == []


# -- outages

async def test_an_outage_at_the_resume(client, gated_llm, store, fake_mcp):
    """Decision 2: the resume is kept as a pause, and what it said is not lost."""
    _fast(client.services)
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    store.fail_commits = True
    reply = await _post(client, rid, "resume", edit_prompt="改")
    assert (reply["status"], reply["pause_reason"]) == ("paused", "state_unavailable")
    for action, body in (("resume", {}), ("abort", {}), ("stop", {}), ("edit", {"prompt": "x"})):
        await _post(client, rid, action, 503, **body)
    store.fail_commits = False
    await _recovered(client.services)
    assert (await store.run_get(rid))["pause_reason"] == "state_unavailable"
    assert (await _statuses(client, rid))[-2:] == [
        ("running", None), ("paused", "state_unavailable")]
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert _texts(last) == ["改"] and [r["content"] for r in _results(last)] == [UNEXECUTED]
    await _completes(client, gated_llm, rid)
    assert fake_mcp.calls("search") == []


async def test_an_outage_while_a_resumed_run_works(client, gated_llm, store, fake_mcp):
    _fast(client.services)
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    store.fail_commits = True
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused", reason="state_unavailable")
    store.fail_commits = False
    await _recovered(client.services)
    await _post(client, rid, "resume")
    run = await _completes(client, gated_llm, rid)
    assert len(fake_mcp.calls("search")) == 2 and run["usage"]["steps"] == 5


async def test_an_outage_at_a_stop(client, gated_llm, store):
    _fast(client.services)
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    store.fail_commits = True
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    store.fail_commits = False
    await _recovered(client.services)
    await _post(client, rid, "resume")
    await _completes(client, gated_llm, rid)


async def test_an_outage_at_an_edit_keeps_the_text(client, gated_llm, store):
    _fast(client.services)
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    store.fail_commits = True
    await _post(client, rid, "edit", prompt="改")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused", reason="state_unavailable")
    store.fail_commits = False
    await _recovered(client.services)
    await _post(client, rid, "resume")
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]["messages"][-1]) == ["改"]
    await _completes(client, gated_llm, rid)


# -- restarts (decision 12)

async def test_a_restart_then_resume_runs_each_tool_once(client, gated_llm, fake_mcp, restart):
    _, rid = await start_run(client, "q")
    for n, query in enumerate("ab", 1):
        await gated_llm.wait_called(n)
        gated_llm.release(tool_call=("l3__search", {"query": query}))
    await gated_llm.wait_called(3)
    client = await restart(client)
    await wait_status(client, rid, "paused", reason="server_restart")
    await _post(client, rid, "resume")
    await gated_llm.wait_called(4)
    assert gated_llm.requests[3]["messages"] == gated_llm.requests[2]["messages"]
    run = await _completes(client, gated_llm, rid)
    assert [c["query"] for c in fake_mcp.calls("search")] == ["a", "b"]
    assert run["usage"]["steps"] == 5


async def test_recover_takes_every_unfinished_run_once(services_factory, store, client_for):
    sid = await store.session_create({})
    unfinished = [await store.run_create({"session_id": sid, "status": s})
                  for s in ("queued", "running", "awaiting_approval", "pausing") * 3]
    settled = {s: await store.run_create({"session_id": sid, "status": s})
               for s in ("paused", "completed", "failed", "aborted")}
    real = store.run_list

    async def a_page(session_id=None, status=None):
        return (await real(session_id, status))[:5]

    store.run_list = a_page
    services = services_factory(store)
    client = client_for(services)
    await asyncio.gather(services.runs.recover(), services.runs.recover())
    await services.runs.recover()
    for rid in unfinished:
        run = await store.run_get(rid)
        assert (run["status"], run["pause_reason"]) == ("paused", "server_restart")
        assert await _statuses(client, rid) == [("paused", "server_restart")]
    for wanted, rid in settled.items():
        run = await store.run_get(rid)
        assert (run["status"], run["pause_reason"]) == (wanted, None)


async def test_a_child_run_is_recovered_but_takes_no_request(services_factory, store, client_for):
    sid = await store.session_create({})
    root = await store.run_create({"session_id": sid, "status": "running"})
    child = await store.run_create(
        {"session_id": sid, "status": "running", "parent_run_id": root})
    client = client_for(services_factory(store))
    await client.services.runs.recover()
    run = await store.run_get(child)
    assert (run["status"], run["pause_reason"]) == ("aborted", None)
    await _post(client, child, "resume", 409)


async def test_recover_leaves_the_runs_of_this_process(client, gated_llm):
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    await client.services.runs.recover()
    assert await status(client, rid) == "running"
    await _completes(client, gated_llm, rid)


async def test_recover_waits_for_the_state_store(services_factory, store):
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "running"})
    real, down = store.run_list, [True]

    async def run_list(session_id=None, status=None):
        if down:
            raise StateUnavailable("down")
        return await real(session_id, status)

    store.run_list = run_list
    services = services_factory(store)
    services.runs.recover_seconds = 0.02
    await services.runs.recover()
    await asyncio.sleep(0.1)
    assert (await store.run_get(rid))["status"] == "running"
    down.clear()
    await wait_until(lambda: store.run_get(rid), lambda r: r["pause_reason"] == "server_restart")


async def test_a_request_for_a_run_not_recovered_yet(services_factory, store, client_for, fake_llm):
    """What a run of an earlier process was doing is over, recovered or not."""
    fake_llm.load([{"text": "ok"}, {"text": "t"}])
    sid = await store.session_create({})
    rid = await store.run_create({"session_id": sid, "status": "running", "prompt": "q"})
    client = client_for(services_factory(store))
    await _post(client, rid, "resume")
    assert (await wait_status(client, rid, "completed"))["result"] == "ok"


# -- follow-ups of the control requests (Task 8 A)

class _Refusing:
    """The store refuses the commits when() holds for, until it is ended."""

    def __init__(self, store, when):
        self._store, self._real, self._when = store, store.commit, when
        store.commit = self._commit

    async def _commit(self, commit_id, run_id, **kwargs):
        if self._when(kwargs):
            raise StateError("INVALID_ARGUMENT", "refused")
        return await self._real(commit_id, run_id, **kwargs)

    def end(self):
        self._store.commit = self._real


def _status_is(wanted):
    return lambda kwargs: (kwargs["run_fields"] or {}).get("status") == wanted


async def _crashed_in_a_tool(client, llm, fake_mcp, restart, turn=SEARCH):
    """A run whose process ended while its first turn's tools ran."""
    _, rid = await start_run(client, "q")
    started, never = asyncio.Event(), asyncio.Event()

    async def stall():
        started.set()
        await never.wait()

    fake_mcp.stall = stall
    llm.release_turn(turn)
    await started.wait()
    client = await restart(client)
    fake_mcp.stall = None
    never.set()
    await wait_status(client, rid, "paused", reason="server_restart")
    return client, rid


async def test_an_edit_after_a_crash_in_a_tool_says_the_outcome_is_unknown(
        client, gated_llm, fake_mcp, restart):
    """A1: the tool may have run."""
    client, rid = await _crashed_in_a_tool(client, gated_llm, fake_mcp, restart)
    await _post(client, rid, "resume", edit_prompt="改")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert [(r["content"], r["is_error"]) for r in _results(last)] == [(OUTCOME_UNKNOWN, True)]
    assert OUTCOME_UNKNOWN == "伺服器中斷，工具可能已執行，請先確認結果"
    await _post(client, rid, "edit", prompt="別查")  # of later calls it is known
    gated_llm.release_turn(SEARCH)
    await gated_llm.wait_called(3)
    last = gated_llm.requests[2]["messages"][-1]
    assert [r["content"] for r in _results(last)] == [UNEXECUTED]
    await _completes(client, gated_llm, rid)


async def test_an_edit_after_a_crash_before_the_tools_says_they_did_not_run(
        client, gated_llm, fake_mcp, restart):
    """A1: while awaiting an approval, no tool of the turn has run."""
    turn = {"tool_calls": SEARCH["tool_calls"] + CODE_EDIT["tool_calls"]}
    rid, _ = await _awaiting(client, gated_llm, turn)
    client = await restart(client)
    await _post(client, rid, "resume", edit_prompt="改")
    await gated_llm.wait_called(2)
    last = gated_llm.requests[1]["messages"][-1]
    assert [r["content"] for r in _results(last)] == [UNEXECUTED] * 2
    await _completes(client, gated_llm, rid)


async def test_a_refused_stop_of_a_queued_run_leaves_it_queued(
        client, gated_llm, full_semaphore, store):
    """A2: it still has the task that will run it."""
    _, rid = await start_run(client, "q")
    refusing = _Refusing(store, _status_is("paused"))
    with pytest.raises(StateError):
        await client.services.runs.stop(rid)
    refusing.end()
    assert await status(client, rid) == "queued"
    client.services.runs._semaphore.release()
    await _completes(client, gated_llm, rid)


async def test_a_refused_edit_or_resume_is_not_remembered(client, gated_llm, store):
    """A3."""
    sid, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    refusing = _Refusing(store, _status_is("pausing"))
    with pytest.raises(StateError):
        await client.services.runs.edit(rid, EditIn(prompt="一"))
    refusing.end()
    await _post(client, rid, "stop")
    gated_llm.release_turn(SEARCH)
    await wait_status(client, rid, "paused")
    refusing = _Refusing(store, _status_is("running"))
    with pytest.raises(StateError):
        await client.services.runs.resume(rid, ResumeIn(edit_prompt="二"))
    refusing.end()

    async def said():
        messages = (await client.get(f"/sessions/{sid}/messages")).json()
        return [m["content"] for m in messages]

    assert await said() == ["q"]
    await _post(client, rid, "resume", edit_prompt="三")
    assert await said() == ["q", "三"]
    await gated_llm.wait_called(2)
    assert _texts(gated_llm.requests[1]["messages"][-1]) == ["三"]
    await _completes(client, gated_llm, rid)


async def test_recover_deletes_the_threads_an_abort_could_not(
        client, gated_llm, store, restart):
    """A4."""
    _, rid = await _stopped_in_first_turn(client, gated_llm, SEARCH)
    real, tried = store.thread_delete, []

    async def thread_delete(thread_id):
        tried.append(thread_id)
        raise StateError("INTERNAL", "not now")

    store.thread_delete = thread_delete
    assert (await _post(client, rid, "abort"))["status"] == "aborted"
    client = await restart(client)
    await client.services.runs.wait_idle()
    assert tried == [f"{rid}:0"] * 2 and await store.checkpoint_list(f"{rid}:0")

    async def works(thread_id):
        tried.append(thread_id)
        return await real(thread_id)

    store.thread_delete = works
    client = await restart(client)
    await client.services.runs.wait_idle()
    assert await store.checkpoint_list(f"{rid}:0") == []
    client = await restart(client)
    await client.services.runs.wait_idle()
    assert len(tried) == 3 and (await store.run_get(rid))["status"] == "aborted"
