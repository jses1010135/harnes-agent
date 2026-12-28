"""Approvals: a call that needs one runs at most once, and only after the user approved that
very call in a round of approvals nothing has interrupted."""

import asyncio
import collections
import hashlib
import json
import random

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agentloop.config import L2Config
from agentloop.llm.client import LLMResponse, Usage
from agentloop.llm.fake import FakeLLM
from agentloop.loop.deps import LoopDeps
from agentloop.loop.react import REPEATED_ID, VOIDED_CALL, build_react
from agentloop.loop.state import OUTCOME_UNKNOWN, UNEXECUTED, first_input
from agentloop.mcp.state_store import InMemoryStateStore, StateError
from agentloop.mcp.tool_gateway import ToolCallError, ToolGateway
from agentloop.models import ApiError, ApprovalIn, CreateRun, EditIn, ResumeIn
from agentloop.web.app import Services
from conftest import (
    all_events, assert_valid_history, assert_valid_requests, run_to_end, start_run, status,
    wait_event, wait_status, wait_until)

EDIT = ("l3__code_edit", {"uri": "code://r/a.py#f", "op": "delete", "dry_run": False})


# -- the brief's

async def test_approve_executes_tool(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "done"}, {"text": "t"}])
    sid, rid = await start_run(client, "刪掉 f")
    req = await wait_event(client, rid, "approval.requested")
    assert req["data"]["args"] == EDIT[1] and await status(client, rid) == "awaiting_approval"
    assert len(fake_mcp.calls("code_edit", dry_run=False)) == 0
    await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "approve"})
    await wait_status(client, rid, "completed"); assert len(fake_mcp.calls("code_edit", dry_run=False)) == 1


async def test_reject_returns_user_rejected(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "ok"}, {"text": "t"}])
    sid, rid = await start_run(client, "q"); req = await wait_event(client, rid, "approval.requested")
    await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "reject", "reason": "不要"})
    await wait_status(client, rid, "completed")
    tr = fake_llm.requests[1]["messages"][-1]["content"][0]
    assert tr["is_error"] and "使用者拒絕" in tr["content"] and len(fake_mcp.calls("code_edit", dry_run=False)) == 0


async def test_dry_run_needs_no_approval(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__code_edit", "input": {**EDIT[1], "dry_run": True}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q"); assert len(fake_mcp.calls("code_edit", dry_run=True)) == 1


async def test_approve_after_stop_is_409(client, fake_llm, fake_mcp):                # Review Focus 2
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}])
    sid, rid = await start_run(client, "q"); req = await wait_event(client, rid, "approval.requested")
    await client.post(f"/runs/{rid}/stop")
    assert (await wait_event(client, rid, "approval.resolved"))["data"]["decision"] == "void"
    r = await client.post(f"/runs/{rid}/approvals/{req['data']['approval_id']}", json={"decision": "approve"})
    assert r.status_code == 409 and len(fake_mcp.calls("code_edit", dry_run=False)) == 0
    assert (await client.post(f"/runs/{rid}/approvals/nope", json={"decision": "approve"})).status_code == 404


async def test_restart_while_awaiting_approval(services_factory, store, fake_llm, fake_mcp, client_for):   # Review Focus 5
    fake_llm.load([{"tool_calls": [dict(name=EDIT[0], input=EDIT[1])]}, {"text": "done"}, {"text": "t"}])
    s1 = services_factory(store); c1 = client_for(s1)
    sid, rid = await start_run(c1, "q"); await wait_event(c1, rid, "approval.requested")
    await s1.shutdown()                                                  # 模擬程序結束
    s2 = services_factory(store); await s2.runs.recover(); c2 = client_for(s2)
    assert (await store.run_get(rid))["pause_reason"] == "server_restart"
    await c2.post(f"/runs/{rid}/resume", json={})
    req2 = await wait_event(c2, rid, "approval.requested", nth=2)
    await c2.post(f"/runs/{rid}/approvals/{req2['data']['approval_id']}", json={"decision": "approve"})
    await wait_status(c2, rid, "completed"); assert len(fake_mcp.calls("code_edit", dry_run=False)) == 1


async def test_huge_tool_result_truncated(client, fake_llm):                        # Review Focus 4
    fake_llm.load([{"tool_calls": [{"name": "l3__huge", "input": {}}]}, {"text": "ok"}, {"text": "t"}])
    await run_to_end(client, "q")
    assert len(fake_llm.requests[1]["messages"][-1]["content"][0]["content"]) <= 20100


# -- helpers

def _edit(path, **args):
    return {"name": "l3__code_edit",
            "input": {"uri": f"code://r/{path}#f", "op": "replace", "new_code": f"new {path}",
                      "dry_run": False, **args}}


SEARCH = {"name": "l3__search", "input": {"query": "x"}}
AB = [_edit("a.py"), _edit("b.py")]
END = [{"text": "done"}, {"text": "t"}]


async def _of(client, rid, type):
    return [e["data"] for e in await all_events(client, rid) if e["type"] == type]


async def _asked(client, rid, total):
    """The run waits, having asked for total approvals so far: all their data."""
    await wait_event(client, rid, "approval.requested", nth=total)
    await wait_status(client, rid, "awaiting_approval")
    asked = await _of(client, rid, "approval.requested")
    assert len(asked) == total
    return asked


async def _started(client, llm, calls, n=None, rest=END):
    llm.load([{"tool_calls": calls}, *rest])
    _, rid = await start_run(client, "q")
    return rid, await _asked(client, rid, len(calls) if n is None else n)


async def _decide(client, rid, asked, decision="approve", expect=200, **more):
    r = await client.post(f"/runs/{rid}/approvals/{asked['approval_id']}",
                          json={"decision": decision, **more})
    assert r.status_code == expect, r.text
    return r.json()


async def _post(client, rid, action, expect=200, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == expect, r.text
    return r.json()


def _results(llm, n):
    """The tool results the n-th request to the LLM ends with."""
    return [b for b in llm.requests[n]["messages"][-1]["content"] if b["type"] == "tool_result"]


def _sha256(text):
    return hashlib.sha256(text.encode()).hexdigest()


async def _pending(client, store, rid):
    [listed] = await client.services.sessions.list()
    count = (await store.run_get(rid))["pending_approvals"]
    assert listed["pending_approvals"] == count
    return count


class _Held:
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


def _writes_decisions(kwargs):
    """The commit of the approve step."""
    return any(w["channel"] == "decisions" for w in kwargs["writes"])


def _fast(services):
    committer = services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.01,), 0.05


async def _available_again(client):
    async def unavailable():
        return client.services.runs.committer.unavailable

    await wait_until(unavailable, lambda down: not down)


# -- the preview (B4)

async def test_the_request_shows_a_preview_and_the_edit_is_bound_to_it(
        client, fake_llm, fake_mcp):
    before = fake_mcp.files["a.py"]
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    assert asked["args"] == _edit("a.py")["input"] and asked["run_id"] == rid
    assert (asked["tool"], asked["server"]) == ("l3__code_edit", "l3")
    assert set(asked) == {"approval_id", "run_id", "tool", "server", "args", "preview"}
    preview = asked["preview"]
    assert set(preview) == {"diff", "files", "base_hashes"}
    assert "+new a.py" in preview["diff"] and preview["files"] == ["a.py"]
    assert preview["base_hashes"] == {"a.py": _sha256(before)}
    [dry] = fake_mcp.calls("code_edit")
    assert dry["dry_run"] is True and dry["expected_hash"] is None
    assert await _of(client, rid, "tool.started") == []
    reply = await _decide(client, rid, asked)
    assert reply == {"run_id": rid, "status": "running", "pause_reason": None}
    run = await wait_status(client, rid, "completed")
    assert run["usage"]["steps"] == 4
    [_, applied] = fake_mcp.calls("code_edit")  # the dry run is not made again
    assert applied == {**dry, "dry_run": False, "expected_hash": _sha256(before)}
    assert await _of(client, rid, "approval.resolved") == [
        {"approval_id": asked["approval_id"], "run_id": rid, "decision": "approve", "by": "user"}]
    assert len(await _of(client, rid, "tool.started")) == 1
    assert len(await _of(client, rid, "tool.finished")) == 1
    assert_valid_requests(fake_llm)


async def test_an_expected_hash_of_the_model_is_kept(client, fake_llm, fake_mcp):
    given = _sha256(fake_mcp.files["a.py"])
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py", expected_hash=given)])
    fake_mcp.files["a.py"] = "changed"
    await _decide(client, rid, asked)
    await wait_status(client, rid, "completed")
    assert [c["expected_hash"] for c in fake_mcp.calls("code_edit")] == [given] * 2
    assert "CONFLICT" in _results(fake_llm, 1)[0]["content"] and fake_mcp.edits == []


async def test_an_undo_gets_no_expected_hash(client, fake_llm, fake_mcp):
    """L3 refuses one: an undo checks the edit's own hashes."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py", op="undo")])
    await _decide(client, rid, asked)
    await wait_status(client, rid, "completed")
    assert [c["expected_hash"] for c in fake_mcp.calls("code_edit")] == [None] * 2


async def test_a_file_changed_after_the_preview_is_a_conflict(client, fake_llm, fake_mcp):
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    fake_mcp.files["a.py"] = "changed"
    await _decide(client, rid, asked)
    await wait_status(client, rid, "completed")
    [result] = _results(fake_llm, 1)
    assert result["is_error"] and "CONFLICT" in result["content"]
    assert fake_mcp.edits == [] and fake_mcp.files["a.py"] == "changed"


async def test_a_failing_dry_run_asks_for_nothing(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [_edit("gone.py")]}, *END])
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")
    [result] = _results(fake_llm, 1)
    assert result["is_error"] and result["content"].startswith("錯誤 NOT_FOUND")
    assert await _of(client, rid, "approval.requested") == []
    assert [e["code"] for e in await _of(client, rid, "tool.error")] == ["NOT_FOUND"]
    assert fake_mcp.calls("code_edit", dry_run=False) == []


async def test_a_failing_dry_run_among_others(client, fake_llm, fake_mcp):
    """Only the call that can be made is asked about, and the error is not lost meanwhile."""
    rid, [asked] = await _started(client, fake_llm, [_edit("gone.py"), _edit("a.py")], n=1)
    await _decide(client, rid, asked)
    await wait_status(client, rid, "completed")
    gone, edited = _results(fake_llm, 1)
    assert "NOT_FOUND" in gone["content"] and not edited["is_error"]
    assert fake_mcp.edits == ["a.py"] and len(fake_mcp.calls("code_edit")) == 3


async def test_arguments_the_schema_does_not_take_ask_for_nothing(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": "l3__code_edit", "input": {"uri": 1}}]}, *END])
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")
    assert "INVALID_ARGUMENT" in _results(fake_llm, 1)[0]["content"]
    assert fake_mcp.calls("code_edit") == []


async def test_a_tool_of_an_untrusted_server_has_no_preview(client, fake_llm, fake_mcp, cfg):
    cfg.mcp_servers.update(L2Config.model_validate(
        {"mcp_servers": {"ext": {"url": fake_mcp.url}}}).mcp_servers)
    tools = client.services.tools = ToolGateway(cfg.mcp_servers)
    await tools.connect()
    try:
        call = {"name": "ext__purge", "input": {"dry_run": True}}
        rid, [asked] = await _started(client, fake_llm, [SEARCH, call], n=1)
        assert "preview" not in asked and asked["server"] == "ext"
        assert fake_mcp.calls("purge") == fake_mcp.calls("search") == []
        await _decide(client, rid, asked)
        await wait_status(client, rid, "completed")
        assert fake_mcp.calls("purge") == [{"dry_run": True}]
        assert len(fake_mcp.calls("search")) == 1
    finally:
        await tools.aclose()


# -- several approvals (B1, B5, B7)

async def test_nothing_runs_until_every_approval_is_decided(client, fake_llm, fake_mcp, store):
    rid, [a, b] = await _started(client, fake_llm, [_edit("a.py"), SEARCH, _edit("b.py")], n=2)
    assert await _pending(client, store, rid) == 2
    published = []
    client.services.events.publish_session = published.append
    reply = await _decide(client, rid, a)
    assert reply["status"] == "awaiting_approval" and await _pending(client, store, rid) == 1
    assert published[-1]["pending_approvals"] == 1
    await asyncio.sleep(0.05)
    assert fake_mcp.edits == fake_mcp.calls("search") == []
    await _decide(client, rid, b, "reject", reason="b 不行")
    run = await wait_status(client, rid, "completed")
    assert run["pending_approvals"] == 0
    first, search, second = _results(fake_llm, 1)
    assert not first["is_error"] and not search["is_error"]
    assert (second["content"], second["is_error"]) == ("使用者拒絕：b 不行", True)
    assert fake_mcp.edits == ["a.py"] and len(fake_mcp.calls("search")) == 1
    assert [(d["decision"], d.get("reason")) for d in await _of(client, rid, "approval.resolved")
            ] == [("approve", None), ("reject", "b 不行")]
    assert_valid_requests(fake_llm)


async def test_a_second_decision_is_409(client, fake_llm, fake_mcp):
    rid, [a, b] = await _started(client, fake_llm, AB)
    await _decide(client, rid, a, "reject")
    await _decide(client, rid, a, "approve", expect=409)
    await _decide(client, rid, b)
    await wait_status(client, rid, "completed")
    await _decide(client, rid, b, expect=409)
    assert (await client.post(f"/runs/{rid}/approvals/nope",
                              json={"decision": "approve"})).status_code == 404
    assert (await client.post(f"/runs/nope/approvals/{b['approval_id']}",
                              json={"decision": "approve"})).status_code == 404
    assert (await client.post(f"/runs/{rid}/approvals/{b['approval_id']}",
                              json={"decision": "void"})).status_code == 422
    assert fake_mcp.edits == ["b.py"]


async def test_two_decisions_at_once_have_one_winner(client, fake_llm, fake_mcp):
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    replies = await asyncio.gather(*[
        client.post(f"/runs/{rid}/approvals/{asked['approval_id']}", json={"decision": d})
        for d in ("approve", "reject", "approve")])
    assert sorted(r.status_code for r in replies) == [200, 409, 409]
    await wait_status(client, rid, "completed")
    [resolved] = await _of(client, rid, "approval.resolved")
    assert len(fake_mcp.edits) == (resolved["decision"] == "approve")


async def test_approve_and_stop_at_once(client, fake_llm, fake_mcp):
    """Whichever comes first: after the stop nothing runs without a new approval."""
    for approve_first in (True, False):
        fake_mcp.edits.clear()
        rid, [asked] = await _started(client, fake_llm, [_edit("a.py")], rest=[])
        approve = client.post(f"/runs/{rid}/approvals/{asked['approval_id']}",
                              json={"decision": "approve"})
        stop = client.post(f"/runs/{rid}/stop")
        both = [approve, stop] if approve_first else [stop, approve]
        codes = [r.status_code for r in await asyncio.gather(*both)]
        assert codes == ([200, 200] if approve_first else [200, 409])
        await wait_status(client, rid, "paused", reason="user_stop")
        assert (await _of(client, rid, "approval.resolved"))[-1]["decision"] == "void"
        await _post(client, rid, "resume")
        await _asked(client, rid, 2)
        assert fake_mcp.edits == []


# -- a void ends the round (B2)

async def test_one_of_two_approved_then_stopped_asks_for_both_again(
        client, fake_llm, fake_mcp, store):
    rid, [a, b] = await _started(client, fake_llm, AB)
    await _decide(client, rid, a)
    await _post(client, rid, "stop")
    assert await _pending(client, store, rid) == 0
    assert [(d["approval_id"], d["decision"], d["by"])
            for d in await _of(client, rid, "approval.resolved")] == [
        (a["approval_id"], "approve", "user"),
        (a["approval_id"], "void", "system"), (b["approval_id"], "void", "system")]
    await _post(client, rid, "resume")
    asked = await _asked(client, rid, 4)
    assert len({d["approval_id"] for d in asked}) == 4 and fake_mcp.edits == []
    assert await _pending(client, store, rid) == 2
    for old in (a, b):
        await _decide(client, rid, old, expect=409)
    for new in asked[2:]:
        await _decide(client, rid, new)
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py", "b.py"]
    assert_valid_requests(fake_llm)


async def test_a_restart_voids_what_was_decided(client, fake_llm, fake_mcp, restart, store):
    rid, [a, b] = await _started(client, fake_llm, AB)
    await _decide(client, rid, a)
    client = await restart(client)
    assert await _pending(client, store, rid) == 0
    for old in (a, b):
        await _decide(client, rid, old, expect=409)
    await _post(client, rid, "resume")
    asked = await _asked(client, rid, 4)
    assert fake_mcp.edits == []
    await _decide(client, rid, asked[2], "reject")
    await _decide(client, rid, asked[3])
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["b.py"]


async def test_a_crash_between_the_approvals_and_the_tools(
        client, fake_llm, fake_mcp, restart, store):
    """Both approved and the approve step stored, but the tools node had not begun."""
    rid, asked = await _started(client, fake_llm, AB)
    held = _Held(store, _writes_decisions)
    real = store.commit

    async def then_crash(commit_id, run_id, **kwargs):
        seqs = await real(commit_id, run_id, **kwargs)
        if _writes_decisions(kwargs):
            await asyncio.Event().wait()  # stored; the process goes no further
        return seqs

    store.commit = then_crash
    held.release()
    for each in asked:
        await _decide(client, rid, each)
    await held.reached.wait()
    await wait_until(lambda: _of(client, rid, "usage.updated"), lambda u: len(u) == 2)
    client = await restart(client)
    store.commit = held._real
    assert [d["decision"] for d in await _of(client, rid, "approval.resolved")] == [
        "approve", "approve", "void", "void"]
    await _post(client, rid, "resume")
    asked = await _asked(client, rid, 4)
    assert fake_mcp.edits == []
    await _decide(client, rid, asked[2])
    assert fake_mcp.edits == []
    await _decide(client, rid, asked[3])
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py", "b.py"]
    assert_valid_requests(fake_llm)


@pytest.mark.parametrize("action,body", [("stop", {}), ("edit", {"prompt": "別改"})])
async def test_a_request_between_the_approvals_and_the_tools(
        client, fake_llm, fake_mcp, store, action, body):
    """Approved, and given to the graph, but not used yet."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    held = _Held(store, _writes_decisions)
    await _decide(client, rid, asked)
    await held.reached.wait()
    request = asyncio.create_task(client.post(f"/runs/{rid}/{action}", json=body))
    await asyncio.sleep(0.05)
    held.release()
    assert (await request).status_code == 200
    if action == "stop":
        await wait_status(client, rid, "paused", reason="user_stop")
        await _post(client, rid, "resume")
        [_, new] = await _asked(client, rid, 2)
        assert fake_mcp.edits == [] and new["approval_id"] != asked["approval_id"]
        await _decide(client, rid, new)
        await wait_status(client, rid, "completed")
        assert fake_mcp.edits == ["a.py"]
    else:
        await wait_status(client, rid, "completed")
        assert [r["content"] for r in _results(fake_llm, 1)] == [UNEXECUTED]
        assert fake_mcp.edits == []
    assert [d["decision"] for d in await _of(client, rid, "approval.resolved")][:2] == [
        "approve", "void"]


async def test_a_stop_while_an_approved_edit_runs(client, fake_llm, fake_mcp):
    """The edit under way ends; the one approved but not begun is void."""
    rid, [a, b] = await _started(client, fake_llm, AB)
    started, go = asyncio.Event(), asyncio.Event()

    async def stall():
        started.set()
        await go.wait()

    fake_mcp.stall = stall
    await _decide(client, rid, a)
    await _decide(client, rid, b)
    await started.wait()
    await _post(client, rid, "stop")
    go.set()
    await wait_status(client, rid, "paused", reason="user_stop")
    assert [d["approval_id"] for d in await _of(client, rid, "approval.resolved")
            if d["decision"] == "void"] == [b["approval_id"]]
    await _post(client, rid, "resume")
    await wait_status(client, rid, "completed")
    first, second = _results(fake_llm, 1)
    assert not first["is_error"] and second["is_error"] and "作廢" in second["content"]
    assert fake_mcp.edits == ["a.py"]


async def test_a_crash_in_an_approved_edit(client, fake_llm, fake_mcp, restart):
    """It may have been made: it is asked for again, and an edit of the prompt says so."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    started = asyncio.Event()

    async def stall():
        started.set()
        await asyncio.Event().wait()

    fake_mcp.stall = stall
    await _decide(client, rid, asked)
    await started.wait()
    client = await restart(client)
    fake_mcp.stall = None
    await _post(client, rid, "resume")
    await _asked(client, rid, 2)
    client = await restart(client)
    await _post(client, rid, "resume")
    await _asked(client, rid, 3)
    await _post(client, rid, "edit", prompt="算了")
    await wait_status(client, rid, "completed")
    assert [r["content"] for r in _results(fake_llm, 1)] == [OUTCOME_UNKNOWN]
    assert fake_mcp.edits == []


async def test_an_outage_at_the_approval_voids_it(client, fake_llm, fake_mcp, store):
    _fast(client.services)
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    store.fail_commits = True
    reply = await _decide(client, rid, asked)
    assert (reply["status"], reply["pause_reason"]) == ("paused", "state_unavailable")
    await _decide(client, rid, asked, expect=503)
    store.fail_commits = False
    await _available_again(client)
    assert [d["decision"] for d in await _of(client, rid, "approval.resolved")] == [
        "approve", "void"]
    await _decide(client, rid, asked, expect=409)
    await _post(client, rid, "resume")
    await _asked(client, rid, 2)
    assert await _pending(client, store, rid) == 1 and fake_mcp.edits == []


async def test_an_outage_after_the_approvals_voids_them(client, fake_llm, fake_mcp, store):
    _fast(client.services)
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    held = _Held(store, _writes_decisions)
    await _decide(client, rid, asked)
    await held.reached.wait()
    store.fail_commits = True
    held.release()
    await wait_status(client, rid, "paused", reason="state_unavailable")
    store.fail_commits = False
    await _available_again(client)
    await _post(client, rid, "resume")
    await _asked(client, rid, 2)
    assert fake_mcp.edits == []


async def test_a_refused_request_leaves_the_approvals_as_they_were(
        client, fake_llm, fake_mcp, store):
    rid, [a, b] = await _started(client, fake_llm, AB)
    runs, real = client.services.runs, store.commit

    async def refuse(*args, **kwargs):
        raise StateError("INVALID_ARGUMENT", "refused")

    store.commit = refuse
    with pytest.raises(StateError):
        await runs.approve(rid, a["approval_id"], ApprovalIn(decision="approve"))
    with pytest.raises(StateError):
        await runs.stop(rid)
    store.commit = real
    await _decide(client, rid, a, "reject")
    store.commit = refuse
    with pytest.raises(StateError):
        await runs.approve(rid, b["approval_id"], ApprovalIn(decision="reject"))
    store.commit = real
    assert await _pending(client, store, rid) == 1 and fake_mcp.edits == []
    await _decide(client, rid, b)
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["b.py"]


async def test_a_loop_switch_after_an_approval(client, fake_llm, fake_mcp):
    client.services.loops.register("other", "loop", build_react)
    rid, [a, b] = await _started(client, fake_llm, AB)
    await _decide(client, rid, a)
    await _post(client, rid, "stop")
    await _post(client, rid, "resume", loop="other")
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == []
    for old in (a, b):
        await _decide(client, rid, old, expect=409)


async def test_an_approved_run_waits_for_a_slot(client, fake_llm, fake_mcp):
    """And a stop while it waits voids the approval."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    slots = client.services.runs._semaphore
    taken = 0
    while not slots.locked():
        await slots.acquire()
        taken += 1
    assert (await _decide(client, rid, asked))["status"] == "queued"
    await _post(client, rid, "stop")
    assert (await _post(client, rid, "resume"))["status"] == "queued"
    for _ in range(taken):
        slots.release()
    [_, new] = await _asked(client, rid, 2)
    assert fake_mcp.edits == []
    await client.services.runs.wait_idle()
    while not slots.locked():
        await slots.acquire()
    assert (await _decide(client, rid, new))["status"] == "queued"
    for _ in range(taken):
        slots.release()
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py"]


async def test_a_call_that_comes_to_need_an_approval_starts_a_new_round(
        client, fake_llm, fake_mcp, store, gateway, monkeypatch):
    """As when a server's tools are listed anew between the approvals and the tools."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py"), SEARCH], n=1)
    held = _Held(store, _writes_decisions)
    await _decide(client, rid, asked)
    await held.reached.wait()
    real = gateway.needs_approval
    monkeypatch.setattr(gateway, "needs_approval",
                        lambda name, args: name == "l3__search" or real(name, args))
    held.release()
    [_, edit, search] = await _asked(client, rid, 3)
    assert (edit["tool"], search["tool"]) == ("l3__code_edit", "l3__search")
    assert edit["approval_id"] != asked["approval_id"]
    assert fake_mcp.edits == fake_mcp.calls("search") == []
    await _decide(client, rid, asked, expect=409)
    await _decide(client, rid, edit)
    await _decide(client, rid, search)
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py"] and len(fake_mcp.calls("search")) == 1


# -- a server that is not there, or not at once

async def _after_a_restart_without_l3(client, llm, cfg, services_factory, store, client_for,
                                      retry_interval):
    """An approval was asked for, then the process ended; the new one could not list l3."""
    rid, _ = await _started(client, llm, [_edit("a.py")])
    await client.services.shutdown()
    tools = ToolGateway(cfg.mcp_servers, retry_interval=retry_interval)
    connection = tools._connections["l3"]
    real = connection.run

    async def down(*args, **kwargs):
        raise ConnectionError("down")

    connection.run = down
    await tools.connect()
    connection.run = real
    services = services_factory(store)
    services.tools = tools
    await services.runs.recover()
    client = client_for(services)
    await _post(client, rid, "resume")
    return client, rid, tools


async def test_tools_not_listed_yet_are_listed_before_asking(
        client, fake_llm, fake_mcp, cfg, services_factory, store, client_for):
    client, rid, tools = await _after_a_restart_without_l3(
        client, fake_llm, cfg, services_factory, store, client_for, 0)
    try:
        [_, asked] = await _asked(client, rid, 2)
        assert "+new a.py" in asked["preview"]["diff"]
        fake_mcp.files["a.py"] = "changed"
        await _decide(client, rid, asked)
        await wait_status(client, rid, "completed")
        assert "CONFLICT" in _results(fake_llm, 1)[0]["content"] and fake_mcp.edits == []
    finally:
        await tools.aclose()


async def test_a_tool_that_is_not_listed_is_not_asked_about(
        client, fake_llm, fake_mcp, cfg, services_factory, store, client_for):
    client, rid, tools = await _after_a_restart_without_l3(
        client, fake_llm, cfg, services_factory, store, client_for, 60)
    try:
        await wait_status(client, rid, "completed")
        [result] = _results(fake_llm, 1)
        assert result["is_error"] and "SOURCE_UNAVAILABLE" in result["content"]
        assert len(await _of(client, rid, "approval.requested")) == 1
        assert fake_mcp.calls("code_edit", dry_run=False) == []
    finally:
        await tools.aclose()


@pytest.mark.parametrize("what", ["relisting", "connecting"])
async def test_a_stop_while_the_server_is_awaited(client, fake_llm, fake_mcp, gateway, what):
    """Approved, but the request is not sent yet: the stop still prevents the edit."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    connection = gateway._connections["l3"]
    reached, go = asyncio.Event(), asyncio.Event()
    if what == "relisting":
        gateway._down("l3")
        gateway._tried["l3"] = float("-inf")
    real = connection._acquire

    async def slow():
        reached.set()
        await go.wait()
        return await real()

    connection._acquire = slow
    await _decide(client, rid, asked)
    await reached.wait()
    await _post(client, rid, "stop")
    go.set()
    await wait_status(client, rid, "paused", reason="user_stop")
    assert fake_mcp.edits == [] and fake_mcp.calls("code_edit", dry_run=False) == []
    assert [d["decision"] for d in await _of(client, rid, "approval.resolved")] == [
        "approve", "void"]
    assert len(await _of(client, rid, "tool.started")) == 1  # told of before it is sent,
    [error] = await _of(client, rid, "tool.error")  # and then that it was not
    assert error["code"] == "WITHDRAWN" and error["message"] == VOIDED_CALL
    assert connection._current is not None  # nothing is wrong with the connection


async def test_an_approval_is_not_used_by_a_call_that_was_not_sent(
        client, fake_llm, fake_mcp, gateway):
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])

    async def refused():
        raise ConnectionError("down")

    gateway._connections["l3"]._acquire = refused
    await _decide(client, rid, asked)
    run = await wait_status(client, rid, "completed")
    assert "SOURCE_UNAVAILABLE" in _results(fake_llm, 1)[0]["content"]
    assert run["approvals"] == {asked["approval_id"]: "void"} and fake_mcp.edits == []


async def test_a_dry_run_out_of_time_has_changed_nothing(client, fake_llm, fake_mcp, gateway):
    fake_llm.load([{"tool_calls": [_edit("a.py")]}, *END])
    gateway._call_timeout = 0.1

    async def stall():
        await asyncio.sleep(0.5)

    fake_mcp.stall = stall
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")
    [result] = _results(fake_llm, 1)
    assert result["is_error"] and result["content"].startswith("錯誤 TIMEOUT")
    assert "可能已經執行" not in result["content"] and "沒有修改" in result["content"]
    assert await _of(client, rid, "approval.requested") == []


# -- odd turns and requests

async def test_calls_with_the_same_id_are_not_run(client, fake_llm, fake_mcp):
    calls = [{**_edit("a.py"), "id": "x"}, {**SEARCH, "id": "y"}, {**_edit("b.py"), "id": "x"}]
    fake_llm.load([{"tool_calls": calls}, *END])
    _, rid = await start_run(client, "q")
    await wait_status(client, rid, "completed")
    results = _results(fake_llm, 1)
    assert [r["tool_use_id"] for r in results] == ["x", "y"]
    assert all(r["is_error"] for r in results)
    assert await _of(client, rid, "approval.requested") == []
    assert fake_mcp.calls("code_edit") == fake_mcp.calls("search") == []
    said = fake_llm.requests[1]["messages"][1]["content"]
    assert [b["id"] for b in said if b["type"] == "tool_use"] == ["x", "y"]  # the API wants that
    assert_valid_requests(fake_llm)


async def _with_turn(client, content, stop_reason, then):
    """A run whose first turn has these very blocks, and then the texts given."""
    llm, sent = client.services.llm, []

    async def complete(**kwargs):
        sent.append(kwargs["messages"])
        if len(sent) == 1:
            return LLMResponse(content=content, stop_reason=stop_reason, compacted=False,
                               context_tokens=1,
                               usage=Usage(input_tokens=1, output_tokens=1), model="fake")
        return await FakeLLM([{"text": then}]).complete(**kwargs)

    llm.complete = complete
    _, rid = await start_run(client, "q")
    return rid, sent


@pytest.mark.parametrize("last", [
    {"type": "thinking", "thinking": "再一次", "signature": "s"},
    {"type": "redacted_thinking", "data": "x"}])
async def test_a_turn_left_ending_in_thinking_is_trimmed(client, last):
    """Without the repeated call, the thinking before it would end the turn."""
    call = {"type": "tool_use", "id": "same", **SEARCH}
    first = {"type": "thinking", "thinking": "想", "signature": "s"}
    rid, sent = await _with_turn(client, [first, call, last, call], "tool_use", "done")
    await wait_status(client, rid, "completed")
    assert_valid_history(sent[1])
    assert sent[1][1]["content"] == [first, call]
    assert _repeated(sent[1][2])


async def test_a_turn_cut_off_while_thinking_adds_no_thinking(client):
    """An edit after such a turn goes on from a history the API takes."""
    call = {"type": "tool_use", "id": "a", **SEARCH}
    cut = {"type": "thinking", "thinking": "想到一半", "signature": "s"}
    rid, sent = await _with_turn(client, [call, cut], "max_tokens", "done")
    await wait_status(client, rid, "completed")
    assert_valid_history(sent[1])
    assert sent[1][1]["content"] == [call]
    assert (await _of(client, rid, "llm.thinking"))[0]["text"] == "想到一半"


def _repeated(message):
    return [b["content"] for b in message["content"]] == [REPEATED_ID]


@pytest.mark.parametrize("request_", ["approve", "stop"])
async def test_a_cancelled_request_is_finished(client, fake_llm, fake_mcp, store, request_):
    """As when the HTTP client goes away while its request is being stored."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    held = _Held(store, lambda kwargs: True)
    runs = client.services.runs
    task = asyncio.create_task(
        runs.stop(rid) if request_ == "stop" else
        runs.approve(rid, asked["approval_id"], ApprovalIn(decision="approve")))
    await held.reached.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    held.release()
    if request_ == "stop":
        await wait_status(client, rid, "paused", reason="user_stop")
        assert (await _of(client, rid, "approval.resolved"))[-1]["decision"] == "void"
        await _post(client, rid, "resume")
        await _asked(client, rid, 2)
        assert fake_mcp.edits == []
    else:
        await wait_status(client, rid, "completed")
        await _decide(client, rid, asked, expect=409)
        assert fake_mcp.edits == ["a.py"]


# -- the graph by itself: what is in a thread approves nothing

async def _driven(gateway, llm, decisions, approvals=None):
    """The graph at its tools node, with decisions in its state. Returns its interrupts."""
    async def emit(type, data):
        pass

    async def no_limit():
        return None

    more = {} if approvals is None else {"approvals": approvals}
    deps = LoopDeps(llm=llm, tools=gateway, emit=emit, system="", limits_check=no_limit, **more)
    graph = build_react(deps).compile(checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t"}}
    calls = [{"type": "tool_use", "id": f"toolu_{i}", **call}
             for i, call in enumerate([SEARCH, _edit("a.py")])]
    state = {**first_input("q"), "decisions": decisions}
    state["messages"].append({"role": "assistant", "content": calls})
    await graph.aupdate_state(config, state, as_node="approve")
    assert (await graph.aget_state(config)).next == ("tools",)
    await graph.ainvoke(None, config, durability="sync")
    return (await graph.aget_state(config)).interrupts


@pytest.mark.parametrize("decision", [
    {"approval_id": "old", "decision": "approve", "reason": None},
    {"decision": "approve"}, {"approval_id": None, "decision": "approve"}])
async def test_a_stale_decision_in_the_state_runs_nothing(gateway, fake_llm, fake_mcp, decision):
    [asked] = await _driven(gateway, fake_llm, {"toolu_1": decision})
    assert [a["tool"] for a in asked.value["approvals"]] == ["l3__code_edit"]
    assert fake_mcp.edits == fake_mcp.calls("search") == [] and fake_llm.requests == []


@pytest.mark.parametrize("send,more", [
    ({"expected_hash": None}, {"preview": {}}), ({}, {"preview": {}}),
    ({"expected_hash": "h"}, {})])
async def test_an_edit_without_a_preview_or_a_hash_is_not_sent(
        gateway, fake_llm, fake_mcp, send, more):
    """Even if it was asked for and approved so."""
    from agentloop.loop.approvals import Approvals

    call = _edit("a.py")
    approvals = Approvals()
    approvals.ask({"calls": ["toolu_0", "toolu_1"], "failed": {}, "approvals": [
        {"approval_id": "a", "tool_use_id": "toolu_1", "tool": call["name"], "server": "l3",
         "args": call["input"], "send": {**call["input"], **send}, **more}]})
    approvals.decide("a", "approve", None)
    fake_llm.load([{"text": "ok"}])
    await _driven(gateway, fake_llm, {"toolu_1": {"approval_id": "a"}}, approvals)
    assert fake_mcp.calls("code_edit") == []
    assert _results(fake_llm, 0)[1]["is_error"]


async def test_an_approval_is_for_one_call_and_one_use():
    from agentloop.loop.approvals import Approvals

    call = {"id": "t1", "name": "x", "input": {"n": 1, "dry_run": False}}
    ask = {"calls": ["t1", "t2"], "failed": {}, "approvals": [
        {"approval_id": i, "tool_use_id": t, "tool": "x", "server": "s", "args": call["input"],
         "send": {"sent": t}} for i, t in (("a", "t1"), ("b", "t2"))]}
    approvals = Approvals()
    approvals.ask(ask)
    assert approvals.fields() == {"pending_approvals": 2,
                                  "approvals": {"a": "pending", "b": "pending"}}
    approvals.decide("a", "approve", None)
    assert approvals.use("a", call) is None and approvals.answer() is None  # b is undecided
    approvals.decide("b", "reject", "no")
    assert set(approvals.answer()) == {"a", "b"} and approvals.answer() is None  # once
    for other in ({**call, "id": "t2"}, {**call, "name": "y"},
                  {**call, "input": {"n": 2, "dry_run": False}},
                  {**call, "input": {"n": True, "dry_run": 0}}):
        assert not approvals.holds("a", other) and approvals.use("a", other) is None
    used = approvals.use("a", call)
    assert (used["decision"], used["send"]) == ("approve", {"sent": "t1"})
    assert approvals.use("a", call) is None
    assert approvals.void() == ["b"]
    assert approvals.use("b", {**call, "id": "t2"}) is None
    # What the record says of an earlier process approves nothing.
    assert Approvals({"a": "approve"}).use("a", call) is None


async def test_a_resume_value_left_in_the_checkpoint_answers_nothing(
        client, fake_llm, fake_mcp, store):
    """LangGraph keeps __resume__ with the checkpoint and gives it to the node again. The
    decisions sent are made to fail before the approve step ends."""
    rid, [asked] = await _started(client, fake_llm, [_edit("a.py")])
    runs = client.services.runs
    run = runs._runs[rid]
    from langgraph.types import Command

    graph = runs._graph(run)
    config = {"configurable": {"thread_id": run.thread_id}}
    stale = {asked["approval_id"]: {"decision": "approve", "reason": None}}
    async for _ in graph.astream(Command(resume=stale), config, stream_mode=["updates", "custom"],
                                 durability="sync"):
        break
    kept = runs.checkpointer.take(run.thread_id)
    kept["writes"] = [w for w in kept["writes"] if w["channel"] == "__resume__"]
    assert kept["writes"]
    await runs._commit(run, {}, kept, [])
    await _post(client, rid, "stop")
    await _post(client, rid, "resume")
    [_, new] = await _asked(client, rid, 2)
    assert fake_mcp.edits == []
    await _decide(client, rid, new)
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py"]


# -- at random: every edit made is checked against the events stored by then

class _Editor:
    """Tools whose code_edit must be approved. Made as an edit is, it is checked."""

    def __init__(self, store, rnd):
        self._store, self._rnd = store, rnd
        self.wrong: list = []
        self.edited = collections.Counter()  # by approval_id

    def tools(self, for_subagent=False):
        schema = {"type": "object", "properties": {"expected_hash": {}, "dry_run": {}}}
        return [{"name": f"l3__{tool}", "server": "l3", "tool": tool, "description": "",
                 "input_schema": schema, "approval": approval}
                for tool, approval in (("search", "never"), ("code_edit", "unless_dry_run"))]

    def needs_approval(self, name, args):
        return name == "l3__code_edit" and args.get("dry_run") is not True

    async def refresh(self):
        pass

    def retry_now(self):
        pass

    def status(self):
        return {}

    async def call_raw(self, server, tool, args):
        assert args["dry_run"] is True
        await asyncio.sleep(self._rnd.random() * .002)
        if self._rnd.random() < .1:
            raise ToolCallError({"text": "錯誤 X: no", "is_error": True, "error": None})
        return {"diff": "d", "files": ["p"], "base_hashes": {"p": "hash"}, "truncated": False}

    async def call(self, name, args, *, claim=None):
        await asyncio.sleep(self._rnd.random() * .003)  # as if listing or connecting
        if claim is not None:
            args = await claim()
        if name == "l3__code_edit":
            self._check(args)
        await asyncio.sleep(self._rnd.random() * .003)
        return {"text": "r", "is_error": False, "error": None}

    def _check(self, args):
        [log] = self._store._events.values()
        asked = [e for e in log if e["type"] == "approval.requested"
                 and e["data"]["args"]["n"] == args["n"]]
        if not asked:
            return self.wrong.append(("never asked for", args))
        last = asked[-1]
        id = last["data"]["approval_id"]
        said = [e["data"]["decision"] for e in log if e["type"] == "approval.resolved"
                and e["data"]["approval_id"] == id]
        rested = [e["data"] for e in log if e["type"] == "run.status" and e["seq"] > last["seq"]
                  and e["data"]["status"] in ("pausing", "paused")]
        self.edited[id] += 1
        if said != ["approve"] or rested or self.edited[id] > 1:
            self.wrong.append((args, said, rested, self.edited[id]))
        if args != {**last["data"]["args"], "dry_run": False, "expected_hash": "hash"}:
            self.wrong.append(("not what was approved", args))


class _Editing:
    """An LLM that mostly edits, one to three calls a turn; no two calls are the same."""

    def __init__(self, rnd):
        self._rnd, self._made, self.tired = rnd, 0, False

    async def complete(self, *, messages, tools, output_schema=None, **_):
        assert_valid_history(messages)
        await asyncio.sleep(self._rnd.random() * .002)
        if output_schema is not None:  # the planner's, replan's, or a graph's check
            asked = output_schema["properties"]
            return LLMResponse(
                content=[], stop_reason="end_turn", compacted=False, context_tokens=1, model="x",
                usage=Usage(input_tokens=1, output_tokens=1),
                json={"steps": ["a", "b"]} if "steps" in asked
                else {"passed": self.tired, "critique": "c"} if "passed" in asked
                else {"scores": {"c1": 5}, "total": 9 if self.tired else 5, "critique": "c"}
                if "scores" in asked
                else {"done": True} if self.tired else {"done": False, "plan": ["c"]})
        content = []
        if tools and not self.tired and self._rnd.random() < .9:
            for _ in range(self._rnd.choice([1, 2, 2, 3])):
                self._made += 1
                tool = self._rnd.choice(["search", "code_edit", "code_edit"])
                content.append({"type": "tool_use", "id": f"tu{self._made}", "name": f"l3__{tool}",
                                "input": {"uri": "code://r/p#f", "n": self._made}})
        return LLMResponse(
            content=content or [{"type": "text", "text": "answer"}],
            stop_reason="tool_use" if content else "end_turn", compacted=False,
            context_tokens=1, model="x",
            usage=Usage(input_tokens=1, output_tokens=1))


class _Slow(InMemoryStateStore):
    def __init__(self, rnd):
        super().__init__()
        self._rnd = rnd

    async def commit(self, *args, **kwargs):
        await asyncio.sleep(self._rnd.random() * .002)
        return await super().commit(*args, **kwargs)


_GRAPH_ARGS = {"graph:reflexion": {"success_criteria": "r", "max_rounds": 10},
               "graph:evaluator_optimizer": {"rubric": ["r"], "max_rounds": 10}}


async def _probe(seed, loop="react"):
    """One run under random requests, restarts and outages. Returns how many edits were made."""
    rnd = random.Random(seed)
    store = _Slow(rnd)
    tools, llm = _Editor(store, rnd), _Editing(rnd)

    def process():
        services = Services.assemble(
            L2Config(max_concurrent_runs=1), store=store, tools=tools, llm=llm)
        _fast(services)
        return services

    services = process()
    sid = (await services.sessions.create())["session_id"]
    rid = (await services.runs.create(sid, CreateRun(
        prompt="q", loop=loop, graph_args=_GRAPH_ARGS.get(loop))))["run_id"]

    async def approvals():
        """Those stored, asked for in any round: old ones are to be refused."""
        return [e["data"]["approval_id"] for e in store._events[rid]
                if e["type"] == "approval.requested"][-4:]

    async def request():
        runs = services.runs
        kind = rnd.choice(["decide"] * 7 + ["stop", "edit", "resume", "resume"])
        try:
            if kind == "decide":
                if ids := await approvals():
                    decision = rnd.choice(["approve", "approve", "approve", "reject"])
                    await runs.approve(rid, rnd.choice(ids), ApprovalIn(decision=decision))
            elif kind == "stop":
                await runs.stop(rid)
            elif kind == "edit":
                await runs.edit(rid, EditIn(prompt="more"))
            else:
                await runs.resume(rid, ResumeIn())
        except ApiError as error:
            assert error.status in (409, 503)

    for _ in range(40):
        store.fail_commits = rnd.random() < .05
        if rnd.random() < .06:
            await services.shutdown()
            services = process()
            await services.runs.recover()
        await asyncio.gather(*[request() for _ in range(rnd.choice([1, 2, 3]))])
        await asyncio.sleep(rnd.random() * .006)
        stored = await store.run_get(rid)
        undecided = sum(s == "pending" for s in stored["approvals"].values())
        assert stored["pending_approvals"] == undecided

    llm.tired, store.fail_commits = True, False
    async with asyncio.timeout(5):
        while (stored := await store.run_get(rid))["status"] != "completed":
            assert stored["status"] != "failed", stored["detail"]
            if services.runs.committer.unavailable:
                pass
            elif stored["status"] == "awaiting_approval":
                for id in [i for i, s in stored["approvals"].items() if s == "pending"]:
                    await services.runs.approve(rid, id, ApprovalIn(decision="approve"))
            elif stored["status"] == "paused":
                await services.runs.resume(rid, ResumeIn())
            await asyncio.sleep(.002)
    await services.runs.wait_idle()
    await services.shutdown()
    assert tools.wrong == []
    log = store._events[rid]
    asked = [e["data"]["approval_id"] for e in log if e["type"] == "approval.requested"]
    resolved = {e["data"]["approval_id"] for e in log if e["type"] == "approval.resolved"}
    assert len(set(asked)) == len(asked) and set(asked) == resolved
    assert json.dumps(stored["approvals"]).count("pending") == 0
    return sum(tools.edited.values())


@pytest.mark.parametrize("loop", ["react", "plan_execute", *_GRAPH_ARGS])
async def test_at_random_no_edit_is_made_without_its_approval(loop):
    made = [await _probe(seed, loop) for seed in range(12)]
    while sum(made) <= 10 and len(made) < 36:  # how many a seed makes depends on the timing
        made.append(await _probe(len(made), loop))
    assert sum(made) > 10  # else this shows nothing
