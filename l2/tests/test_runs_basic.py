"""A run from creation to its result: the ReAct graph, step commits and the REST around it."""

import asyncio

import pytest

from agentloop.loop.react import TRUNCATED_CALL, sendable
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.runs.run import Run as _Run
from conftest import (
    all_events, run_to_end, start_run, status, wait_run_events, wait_status, wait_until)


async def test_run_to_completion_with_tool(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "完成"}, {"text": "標題"}])
    sid = (await client.post("/sessions")).json()["session_id"]
    rid = (await client.post(f"/sessions/{sid}/runs", json={"prompt": "找 x", "loop": "react"})).json()["run_id"]
    events = await wait_run_events(client, rid, until="run.result")
    types = [e["type"] for e in events]
    assert types[0] == "run.status" and {"tool.started", "tool.finished", "usage.updated", "progress"} <= set(types)
    assert events[-1]["data"]["text"] == "完成"
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    assert (await client.get(f"/runs/{rid}")).json()["run"]["status"] == "completed"


async def test_tool_results_in_single_user_message(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "a"}}, {"name": "l3__search", "input": {"query": "b"}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "兩個查詢")
    second = fake_llm.requests[1]["messages"]
    assert second[-1]["role"] == "user" and [b["type"] for b in second[-1]["content"]] == ["tool_result", "tool_result"]


async def test_history_is_append_only(client, fake_llm):
    fake_llm.load([{"thinking": "想", "tool_calls": [{"name": "l3__search", "input": {"query": "a"}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q")
    first, second = fake_llm.requests[0]["messages"], fake_llm.requests[1]["messages"]
    assert second[:len(first)] == first and second[len(first)]["content"][0]["type"] == "thinking"


async def test_create_errors(client, unavailable_store_client):
    sid = (await client.post("/sessions")).json()["session_id"]
    assert (await client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "nope"})).status_code == 422
    assert (await client.post("/sessions/none/runs", json={"prompt": "x"})).status_code == 404
    assert (await unavailable_store_client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})).status_code == 503


async def test_concurrent_create_one_wins(client, slow_llm):                         # Review Focus 3
    sid = (await client.post("/sessions")).json()["session_id"]
    codes = sorted(r.status_code for r in await asyncio.gather(*[client.post(f"/sessions/{sid}/runs", json={"prompt": "x", "loop": "react"}) for _ in range(2)]))
    assert codes == [201, 409]


async def test_memory_write_failure_emits_event(client, fake_llm, store):
    store.fail_memory_write = True; fake_llm.load([{"text": "ok"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    assert any(e["type"] == "memory.error" and e["data"]["user_message_lost"] for e in await all_events(client, rid))


# -- what the agent node does with a turn

def _last_results(request):
    return request["messages"][-1]["content"]


async def test_cut_off_turn_runs_no_tool_but_answers_each_call(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "a"}}], "stop_reason": "max_tokens"},
                   {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q")
    results = _last_results(fake_llm.requests[1])
    assert results == [{"type": "tool_result", "tool_use_id": "toolu_1",
                        "content": TRUNCATED_CALL, "is_error": True}]
    assert fake_mcp.calls("search") == []


@pytest.mark.parametrize("cut", [{}, {"thinking": "想到一半"}, {"text": "一半"}])
@pytest.mark.parametrize("reason", [
    "max_tokens", "model_context_window_exceeded", "pause_turn", "tool_use"])
async def test_an_answer_that_was_cut_off_is_not_the_result(client, fake_llm, cut, reason):
    fake_llm.load([{**cut, "stop_reason": reason, "usage": {
        "input_tokens": 5, "output_tokens": 5}}])
    _, rid = await start_run(client, "q")
    run = await wait_status(client, rid, "paused", reason="llm_error")
    assert run["detail"] == f"output truncated ({reason})" and run["usage"]["tokens"] == 10
    events = await all_events(client, rid)
    assert events[-1]["data"]["detail"] == run["detail"]
    # No text of it is told as final: the request is made again on resume.
    assert not {"run.result", "llm.token", "llm.thinking"} & {e["type"] for e in events}
    fake_llm.load([{"text": "全部"}, {"text": "t"}])
    assert (await client.post(f"/runs/{rid}/resume", json={})).status_code == 200
    assert (await wait_status(client, rid, "completed"))["result"] == "全部"
    assert fake_llm.requests[0] == fake_llm.requests[1]


@pytest.mark.parametrize("turn", [
    {"text": "ok", "stop_reason": "stop_sequence"}, {"thinking": "想", "stop_reason": "end_turn"},
    {"stop_reason": "end_turn"}])
async def test_an_answer_that_ended_is_the_result_even_if_empty(client, fake_llm, turn):
    fake_llm.load([turn, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    result = [e["data"] for e in await all_events(client, rid) if e["type"] == "run.result"]
    assert result == [{"text": turn.get("text", "")}]


async def test_invalid_tool_input_is_an_error_result_not_a_call(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": 5}}]}, {"text": "ok"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    result = _last_results(fake_llm.requests[1])[0]
    assert result["is_error"] and "INVALID_ARGUMENT" in result["content"]
    assert fake_mcp.calls("search") == []
    assert any(e["type"] == "tool.error" for e in await all_events(client, rid))


async def test_tool_error_result_and_event(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__boom", "input": {}}]}, {"text": "ok"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    result = _last_results(fake_llm.requests[1])[0]
    assert result["is_error"] and result["content"] == "錯誤 NOT_FOUND: nothing there（look elsewhere）"
    error = next(e for e in await all_events(client, rid) if e["type"] == "tool.error")
    assert error["data"]["code"] == "NOT_FOUND" and error["data"]["tool"] == "l3__boom"


async def test_blocks_before_a_fallback_are_left_out_and_not_run(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "after"}}]}, {"text": "ok"}, {"text": "t"}])
    real = fake_llm.complete
    before = [{"type": "thinking", "thinking": "x", "signature": "s"},
              {"type": "text", "text": "partial "},
              {"type": "tool_use", "id": "toolu_old", "name": "l3__search", "input": {"query": "before"}},
              {"type": "fallback", "from": {"model": "a"}, "to": {"model": "b"}}]

    async def with_fallback(**kwargs):
        response = await real(**kwargs)
        if len(fake_llm.requests) == 1:
            response["content"] = before + response["content"]
        return response

    fake_llm.complete = with_fallback
    await run_to_end(client, "q")
    sent = fake_llm.requests[1]["messages"][1]["content"]
    assert [b["type"] for b in sent] == ["text", "fallback", "tool_use"]
    assert [c["query"] for c in fake_mcp.calls("search")] == ["after"]
    assert [r["tool_use_id"] for r in _last_results(fake_llm.requests[1])] == ["toolu_1"]


def test_sendable_keeps_paired_server_tools_only():
    content = [{"type": "server_tool_use", "id": "a"}, {"type": "web_search_tool_result", "tool_use_id": "a"},
               {"type": "server_tool_use", "id": "b"}, {"type": "redacted_thinking"}, {"type": "compaction"},
               {"type": "fallback"}, {"type": "thinking"}]
    assert [b.get("id") or b["type"] for b in sendable(content)] == [
        "a", "web_search_tool_result", "compaction", "fallback", "thinking"]
    assert sendable(content[:2]) == content[:2]


# -- what a run stores and publishes

async def test_published_events_are_the_stored_ones_and_the_cache_goes(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "完成"}, {"text": "t"}])
    hub, published = client.services.events, []
    real = hub.publish

    def record(root, ev):
        published.append(ev)
        real(root, ev)

    hub.publish = record
    _, rid = await run_to_end(client, "q")
    stored = await all_events(client, rid)
    assert [e for e in published if e["seq"] is not None] == stored
    assert {e["type"] for e in published if e["seq"] is None} <= {"llm.token", "llm.thinking"}
    assert all("_run_id" not in e["data"] for e in published)
    assert rid not in hub.cached_runs()


async def test_final_text_is_stored_once_per_step(client, fake_llm):
    fake_llm.load([{"thinking": "想一下", "text": "答案"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    finals = [(e["type"], e["data"]["text"]) for e in await all_events(client, rid)
              if e["type"] in ("llm.token", "llm.thinking")]
    assert finals == [("llm.thinking", "想一下"), ("llm.token", "答案")]


async def test_run_record_has_usage_progress_and_result(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}, {"text": "done"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    run = (await client.get(f"/runs/{rid}")).json()
    assert run["children"] == [] and run["run"]["result"] == "done"
    assert run["run"]["usage"]["steps"] == 3 and run["run"]["usage"]["tokens"] == 4
    assert run["run"]["progress"] == {"mode": "activity", "label": "思考中", "current": 3}
    progress = [e["data"] for e in await all_events(client, rid) if e["type"] == "progress"]
    assert [p["label"] for p in progress] == ["思考中", "執行 l3__search", "思考中"]
    assert [p["current"] for p in progress] == [1, 2, 3]


async def test_get_unknown_run_is_404(client):
    assert (await client.get("/runs/nope")).status_code == 404


async def test_step_limit_pauses(client, fake_llm):
    fake_llm.load([{"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}])
    _, rid = await start_run(client, "q", limits={"steps": 2})
    await wait_status(client, rid, "paused", reason="limit_steps")
    assert any(e["type"] == "limit.reached" and e["data"] == {"kind": "steps"}
               for e in await all_events(client, rid))


async def test_a_call_needing_approval_waits_unrun(client, fake_llm, fake_mcp):
    edit = {"uri": "code://repo/app.py#f", "op": "replace", "dry_run": False}
    fake_llm.load([{"tool_calls": [{"name": "l3__code_edit", "input": edit}]}])
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "awaiting_approval")
    requested = next(e for e in await all_events(client, rid) if e["type"] == "approval.requested")
    assert requested["data"]["args"] == edit and requested["data"]["server"] == "l3"
    assert (await client.get(f"/runs/{rid}")).json()["run"]["pending_approvals"] == 1
    assert fake_mcp.calls("code_edit", dry_run=False) == []


async def test_too_large_state_fails_the_run(client, fake_llm, store):
    fake_llm.load([{"text": "ok"}])
    real = store.commit

    async def refuse(commit_id, run_id, **kwargs):
        if kwargs.get("checkpoint") is not None:
            raise StateError("TOO_LARGE", "too big")
        return await real(commit_id, run_id, **kwargs)

    store.commit = refuse
    _, rid = await start_run(client, "q")
    run = await wait_status(client, rid, "failed")
    assert run["detail"] == "state too large"
    status = [e for e in await all_events(client, rid) if e["type"] == "run.status"][-1]
    assert status["data"] == {"status": "failed", "pause_reason": None, "detail": "state too large"}


async def test_a_run_waits_for_a_free_slot(client, full_semaphore):
    _, rid = await start_run(client, "q")
    await asyncio.sleep(0.1)
    assert await status(client, rid) == "queued"


async def test_state_outage_pauses_in_memory_then_is_stored(client, gated_llm, store):
    committer = client.services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.01,), 0.05
    _, rid = await start_run(client, "q")
    await gated_llm.wait_called(1)
    store.fail_commits = True
    gated_llm.release(text="ok")
    await wait_status(client, rid, "paused", reason="state_unavailable")
    sid2 = (await client.post("/sessions")).json()["session_id"]
    assert (await client.post(f"/sessions/{sid2}/runs", json={"prompt": "x"})).status_code == 503
    store.fail_commits = False
    await wait_until(lambda: store.run_get(rid), lambda r: r["pause_reason"] == "state_unavailable")
    types = [e["type"] for e in await all_events(client, rid)]
    assert types[-1] == "run.status" and "llm.token" in types  # the kept step is there


# -- outages and refusals of the commits that settle a run

SEARCH = {"tool_calls": [{"name": "l3__search", "input": {"query": "x"}}]}


def _fast(client):
    committer = client.services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.01,), 0.05
    return committer


def _break_commits(store, when, error=None):
    """Commits for which when(kwargs) holds fail, as an outage unless error is given. An
    outage takes every commit with it and lasts until _restore()."""
    real, state = store.commit, {"down": False, "over": False, "error": error}

    async def commit(commit_id, run_id, **kwargs):
        if when(kwargs):
            if state["error"] is not None:
                raise state["error"]
            state["down"] = not state["over"]
        if state["down"]:
            raise StateUnavailable("down")
        return await real(commit_id, run_id, **kwargs)

    async def available():
        return not state["down"]

    store.commit, store.available = commit, available
    return state


def _restore(state):
    state.update(down=False, over=True)


def _with_status(*statuses):
    return lambda kwargs: (kwargs.get("run_fields") or {}).get("status") in statuses


async def _recovered(client):
    async def unavailable():
        return client.services.runs.committer.unavailable

    await wait_until(unavailable, lambda down: not down)


async def _statuses(client, rid):
    return [e["data"]["status"] for e in await all_events(client, rid) if e["type"] == "run.status"]


async def test_outage_at_the_completed_commit(client, fake_llm, store):
    fake_llm.load([{"text": "done"}, {"text": "標題"}, {"text": "again"}])
    _fast(client)
    outage = _break_commits(store, _with_status("completed"))
    sid, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")  # as L2 knows it
    assert (await store.run_get(rid))["status"] == "running"
    _restore(outage)
    await _recovered(client)
    await client.services.sessions.wait_idle()
    run = await store.run_get(rid)
    assert (run["status"], run["pause_reason"], run["result"]) == ("completed", None, "done")
    assert await _statuses(client, rid) == ["queued", "running", "completed"]
    assert rid not in client.services.runs._runs and rid not in client.services.events.cached_runs()
    assert (await store.session_get(sid))["meta"]["title"] == "標題"
    again = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert again.status_code == 201


async def test_outage_at_the_awaiting_approval_commit(client, fake_llm, store):
    edit = {"uri": "code://repo/app.py#f", "op": "replace", "dry_run": False}
    fake_llm.load([{"tool_calls": [{"name": "l3__code_edit", "input": edit}]}])
    _fast(client)
    outage = _break_commits(store, _with_status("awaiting_approval"))
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "awaiting_approval")
    _restore(outage)
    await _recovered(client)
    run = await store.run_get(rid)
    assert (run["status"], run["pause_reason"], run["pending_approvals"]) == ("awaiting_approval", None, 1)
    assert await _statuses(client, rid) == ["queued", "running", "awaiting_approval"]
    assert rid in client.services.runs._runs


async def test_outage_at_the_failed_commit(client, fake_llm, store):
    _fast(client)  # the LLM's script is empty: the run fails
    outage = _break_commits(store, _with_status("failed"))
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "failed")
    _restore(outage)
    await _recovered(client)
    statuses = [e["data"] for e in await all_events(client, rid) if e["type"] == "run.status"]
    assert [s["status"] for s in statuses] == ["queued", "running", "failed"] and statuses[-1]["detail"]
    assert rid not in client.services.runs._runs


async def test_a_kept_commit_refused_as_too_large_fails_the_run(client, fake_llm, store):
    fake_llm.load([{"text": "done"}])
    _fast(client)
    outage = _break_commits(store, lambda kwargs: kwargs.get("checkpoint") is not None)
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "paused", reason="state_unavailable")
    outage["error"] = StateError("TOO_LARGE", "big")  # up again, but it will not take it
    _restore(outage)
    await _recovered(client)
    run = await store.run_get(rid)
    assert (run["status"], run["detail"]) == ("failed", "state too large")
    assert await _statuses(client, rid) == ["queued", "running", "failed"]
    assert "llm.token" in [e["type"] for e in await all_events(client, rid)]
    assert rid not in client.services.runs._runs


async def test_a_refused_failure_is_stored_without_the_steps_events(client, fake_llm, store):
    fake_llm.load([{"text": "done"}])

    def step_events(kwargs):
        return any(e["type"] == "llm.token" for e in kwargs.get("events", ()))

    _break_commits(store, step_events, StateError("TOO_LARGE", "big"))
    sid, rid = await start_run(client, "q")
    await client.services.runs.wait_idle()
    run = await store.run_get(rid)
    assert (run["status"], run["detail"]) == ("failed", "state too large")
    assert await _statuses(client, rid) == ["queued", "running", "failed"]
    again = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert again.status_code == 201


async def test_a_failure_refused_every_time_is_given_up(client, fake_llm, store):
    _fast(client)
    outage = _break_commits(store, _with_status("failed"))
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "failed")
    outage["error"] = StateError("INTERNAL", "no")
    _restore(outage)
    await _recovered(client)
    assert rid not in client.services.runs._runs


# -- resuming, and what each step's commit holds

async def _drive_again(client, rid):
    """Go on from what the store has, as a resume after a restart does."""
    runs = client.services.runs
    run = _Run(await client.services.store.run_get(rid))
    runs._runs[rid] = run
    runs._start(run)
    await runs.wait_idle()


async def test_resuming_does_not_count_a_finished_step_again(client, fake_llm, store):
    fake_llm.load([SEARCH, {"text": "done"}, {"text": "t"}])
    _fast(client)

    def third_step(kwargs):
        return (kwargs.get("run_fields") or {}).get("usage", {}).get("steps") == 3

    outage = _break_commits(store, third_step)
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "paused", reason="state_unavailable")
    _restore(outage)
    await _recovered(client)
    await _drive_again(client, rid)
    run = await store.run_get(rid)
    assert run["status"] == "completed" and run["usage"]["steps"] == 3 and run["result"] == "done"
    events = await all_events(client, rid)
    assert [e["data"]["used"]["steps"] for e in events if e["type"] == "usage.updated"] == [1, 2, 3]


async def test_a_finished_thread_driven_again_keeps_its_result(client, fake_llm, store):
    fake_llm.load([{"text": "done"}, {"text": "t"}])
    _, rid = await run_to_end(client, "q")
    await _drive_again(client, rid)
    run = await store.run_get(rid)
    assert run["result"] == "done" and run["usage"]["steps"] == 1


async def test_each_steps_commit_holds_its_nodes_writes(client, fake_llm, store):
    fake_llm.load([SEARCH, {"text": "done"}, {"text": "t"}])
    steps = []

    def record(kwargs):
        if any(e["type"] == "usage.updated" for e in kwargs.get("events", ())):
            steps.append([w["channel"] for w in kwargs["writes"]])
        return False

    _break_commits(store, record)
    await run_to_end(client, "q")
    assert len(steps) == 3 and all("messages" in channels for channels in steps)


async def test_an_unexpected_error_while_creating_leaves_no_active_run(client, fake_llm, store):
    fake_llm.load([{"text": "ok"}, {"text": "t"}])
    sid = (await client.post("/sessions")).json()["session_id"]
    _break_commits(store, _with_status("queued"), RuntimeError("odd"))
    with pytest.raises(RuntimeError):
        await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert client.services.runs._runs == {}
    [run] = await store.run_list(sid)
    assert run["status"] == "failed" and "odd" in run["detail"]
    del store.commit
    again = await client.post(f"/sessions/{sid}/runs", json={"prompt": "x"})
    assert again.status_code == 201
    await wait_status(client, again.json()["run_id"], "completed")
