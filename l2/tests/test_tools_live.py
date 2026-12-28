"""A tool call is told of when it starts: tool.started and the progress are stored and
published before the call, not with its step. And what that commit in the middle of a node may
not change: the order of the log, and that no edit is made on a void approval."""

import asyncio

import pytest

from agentloop.loop.react import VOIDED_CALL
from agentloop.loop.state import OUTCOME_UNKNOWN
from agentloop.loop.subagent import SPAWN
from agentloop.mcp.state_store import StateUnavailable
from conftest import all_events, start_run, wait_event, wait_status, wait_until

SEARCH = {"name": "l3__search", "input": {"query": "x"}}
BOOM = {"name": "l3__boom", "input": {}}
EDIT = {"name": "l3__code_edit", "input": {
    "uri": "code://r/a.py#f", "op": "replace", "new_code": "new", "dry_run": False}}
END = [{"text": "ok"}, {"text": "t"}]
TOOLS = ("tool.started", "tool.finished", "tool.error")

pytestmark = pytest.mark.usefixtures("valid_requests")


class _Stall:
    """Holds every call that reaches the server until released, each by its own release()."""

    def __init__(self, server):
        self._reached, self._go = asyncio.Semaphore(0), asyncio.Semaphore(0)
        server.stall = self._call

    async def _call(self):
        self._reached.release()
        await self._go.acquire()

    async def reached(self):
        await asyncio.wait_for(self._reached.acquire(), 5)

    def release(self):
        self._go.release()


def _fast(client):
    committer = client.services.runs.committer
    committer._retry_delays, committer._probe_seconds = (0.001,), 0.01


async def _tools(client, rid):
    return [(e["type"], e["data"]["tool"]) for e in await all_events(client, rid)
            if e["type"] in TOOLS]


async def _in_order(client, rid):
    events = await all_events(client, rid)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    return events


async def _post(client, rid, action, **body):
    r = await client.post(f"/runs/{rid}/{action}", json=body)
    assert r.status_code == 200, r.text


def _outage(store, nth):
    """The store goes away at the nth commit of a tool.started. Returns what brings it back."""
    real, state = store.commit, {"seen": 0, "down": False}

    async def commit(*args, **kwargs):
        if any(e["type"] == "tool.started" for e in kwargs.get("events") or ()):
            state["seen"] += 1
            state["down"] = state["down"] or state["seen"] == nth
        if state["down"]:
            raise StateUnavailable("down")
        return await real(*args, **kwargs)

    store.commit = commit
    return lambda: state.update(down=False, seen=nth)


async def _back(client, back):
    back()

    async def down():
        return client.services.runs.committer.unavailable

    await wait_until(down, lambda down: not down)


async def test_a_call_is_stored_and_published_before_it_is_made(client, fake_llm, fake_mcp):
    fake_llm.load([{"text": "找一下", "tool_calls": [SEARCH, BOOM]}, *END])
    stall = _Stall(fake_mcp)
    live = []
    publish = client.services.events.publish
    client.services.events.publish = lambda root, ev: (live.append(ev), publish(root, ev))
    _, rid = await start_run(client, "q")
    await stall.reached()
    assert await _tools(client, rid) == [("tool.started", "l3__search")]
    assert [e["type"] for e in live if e["type"] in TOOLS] == ["tool.started"]
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert run["progress"] == {"mode": "activity", "label": "執行 l3__search", "current": 2}
    stall.release()
    await stall.reached()
    first = [("tool.started", "l3__search"), ("tool.finished", "l3__search")]
    assert await _tools(client, rid) == [*first, ("tool.started", "l3__boom")]
    run = (await client.get(f"/runs/{rid}")).json()["run"]
    assert run["progress"] == {"mode": "activity", "label": "執行 l3__boom", "current": 2}
    stall.release()
    await wait_status(client, rid, "completed")
    assert await _tools(client, rid) == [
        *first, ("tool.started", "l3__boom"), ("tool.error", "l3__boom")]
    events = await _in_order(client, rid)
    published = [e["seq"] for e in live if e["seq"] is not None]
    assert published == [e["seq"] for e in events]  # each once, in the order of the log
    types = [e["type"] for e in events]
    assert types.index("llm.token") < types.index("tool.started")


async def test_the_calls_of_a_child_too(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [{"name": SPAWN, "input": {"task": "x"}}]},
                   {"tool_calls": [SEARCH]}, {"text": "c"}, *END])
    stall = _Stall(fake_mcp)
    _, rid = await start_run(client, "q")
    await stall.reached()
    events = [e for e in await _in_order(client, rid)
              if e["type"] in ("tool.started", "subagent.spawned")]
    assert [(e["type"], e["data"].get("tool")) for e in events] == [
        ("tool.started", SPAWN), ("subagent.spawned", None), ("tool.started", "l3__search")]
    assert events[0]["run_id"] == rid != events[2]["run_id"]
    stall.release()
    await wait_status(client, rid, "completed")
    await _in_order(client, rid)


async def test_an_approved_call_is_told_of_before_it_is_sent(client, fake_llm, fake_mcp):
    fake_llm.load([{"tool_calls": [EDIT]}, *END])
    _, rid = await start_run(client, "q")
    asked = (await wait_event(client, rid, "approval.requested"))["data"]
    await wait_status(client, rid, "awaiting_approval")
    stall = _Stall(fake_mcp)
    await _post(client, rid, f"approvals/{asked['approval_id']}", decision="approve")
    await stall.reached()
    assert await _tools(client, rid) == [("tool.started", "l3__code_edit")]
    stall.release()
    await wait_status(client, rid, "completed")
    assert fake_mcp.edits == ["a.py"]


async def test_what_voids_the_approval_while_the_start_is_stored(
        client, fake_llm, fake_mcp, store):
    """The approval held before that commit; it is looked at again after, and only that counts."""
    fake_llm.load([{"tool_calls": [EDIT]}, *END])
    _, rid = await start_run(client, "q")
    asked = (await wait_event(client, rid, "approval.requested"))["data"]
    await wait_status(client, rid, "awaiting_approval")
    real, voided = store.commit, []

    async def commit(commit_id, run_id, **kwargs):
        if any(e["type"] == "tool.started" for e in kwargs.get("events") or ()):
            # What a request does first, without the run's lock, which this commit has.
            voided.extend(client.services.runs._runs[rid].approvals.void())
        return await real(commit_id, run_id, **kwargs)

    store.commit = commit
    await _post(client, rid, f"approvals/{asked['approval_id']}", decision="approve")
    await wait_status(client, rid, "completed")
    assert voided == [asked["approval_id"]]
    assert fake_mcp.edits == [] and fake_mcp.calls("code_edit", dry_run=False) == []
    [result] = fake_llm.requests[1]["messages"][-1]["content"]
    assert result["is_error"] and result["content"] == VOIDED_CALL
    # It does not look as if it still ran.
    assert await _tools(client, rid) == [
        ("tool.started", "l3__code_edit"), ("tool.error", "l3__code_edit")]


async def test_an_outage_before_the_first_call(client, gated_llm, fake_mcp, store):
    _fast(client)
    back = _outage(store, 1)
    _, rid = await start_run(client, "q")
    gated_llm.release_turn({"tool_calls": [SEARCH, SEARCH]})
    await wait_status(client, rid, "paused", reason="state_unavailable")
    assert fake_mcp.calls("search") == []
    await _back(client, back)
    await _post(client, rid, "resume", edit_prompt="改做 B")
    await gated_llm.wait_called(2)
    results = gated_llm.requests[1]["messages"][-1]["content"][:2]
    assert [r["is_error"] for r in results] == [True] * 2
    assert OUTCOME_UNKNOWN not in [r["content"] for r in results]  # nothing was called
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    await _in_order(client, rid)


@pytest.mark.parametrize("edits", [False, True])
async def test_an_outage_between_two_calls(client, gated_llm, fake_mcp, store, edits):
    _fast(client)
    back = _outage(store, 2)
    _, rid = await start_run(client, "q")
    gated_llm.release_turn({"tool_calls": [SEARCH, BOOM]})
    await wait_status(client, rid, "paused", reason="state_unavailable")
    assert len(fake_mcp.calls("search")) == 1 and fake_mcp.calls("boom") == []
    await _back(client, back)
    await _post(client, rid, "resume", **({"edit_prompt": "改做 B"} if edits else {}))
    await gated_llm.wait_called(2)
    results = gated_llm.requests[1]["messages"][-1]["content"][:2]
    if edits:
        assert [r["content"] for r in results] == [OUTCOME_UNKNOWN] * 2
    else:  # the node is run again, and tells of its calls again
        assert [r["is_error"] for r in results] == [False, True]
        assert (await _tools(client, rid)).count(("tool.started", "l3__search")) == 2
    assert len(fake_mcp.calls("search")) == (1 if edits else 2)
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    await _in_order(client, rid)


async def test_after_a_restart_the_call_is_told_of_again(
        services_factory, client_for, store, gated_llm, fake_mcp):
    first = services_factory(store)
    client = client_for(first)
    stall = _Stall(fake_mcp)
    _, rid = await start_run(client, "q")
    gated_llm.release_turn({"tool_calls": [SEARCH]})
    await stall.reached()
    await first.shutdown()
    second = services_factory(store)
    await second.runs.recover()
    client = client_for(second)
    await _post(client, rid, "resume")
    await stall.reached()
    assert await _tools(client, rid) == [("tool.started", "l3__search")] * 2
    stall.release()
    stall.release()
    gated_llm.release("ok")
    await wait_status(client, rid, "completed")
    await _in_order(client, rid)
