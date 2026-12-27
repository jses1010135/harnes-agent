"""StepCommitter: one commit_id per step, retried, kept while the store is down (D7)."""

import asyncio

import pytest

from agentloop.mcp.state_store import InMemoryStateStore, StateError, StateUnavailable
from agentloop.runs.committer import StepCommitter
from conftest import wait_until

EV = {"seq": None, "run_id": None, "type": "progress", "ts": "t", "data": {"n": 1}}


class Flaky(InMemoryStateStore):
    def __init__(self):
        super().__init__()
        self.ids: list[str] = []
        self.fail_next = 0
        self.down = False

    async def available(self):
        return not self.down

    async def commit(self, commit_id, run_id, **kwargs):
        self.ids.append(commit_id)
        if self.fail_next:
            self.fail_next -= 1
            raise StateUnavailable("blip")
        return await super().commit(commit_id, run_id, **kwargs)


@pytest.fixture
async def flaky():
    store = Flaky()
    sid = await store.session_create({})
    store.rid = await store.run_create({"session_id": sid, "status": "running"})
    return store


def _committer(store, **callbacks):
    return StepCommitter(
        store, callbacks.get("on_unavailable", lambda run_id: None),
        callbacks.get("on_recovered", _nothing), retry_delays=(0.01, 0.01, 0.01),
        probe_seconds=0.02)


async def _nothing(*args):
    pass


async def test_retries_use_one_commit_id(flaky):
    flaky.fail_next = 2
    committer = _committer(flaky)
    assert await committer.commit(flaky.rid, events=[{**EV, "run_id": flaky.rid}]) == [1]
    assert len(flaky.ids) == 3 and len(set(flaky.ids)) == 1
    assert not committer.unavailable


async def test_a_commit_that_keeps_failing_is_kept_and_sent_later(flaky):
    down, recovered = [], []

    async def on_recovered(run_id, events, seqs):
        recovered.append((run_id, [e["data"] for e in events], seqs))

    committer = _committer(flaky, on_unavailable=down.append, on_recovered=on_recovered)
    flaky.fail_next, flaky.down = 10, True
    with pytest.raises(StateUnavailable):
        await committer.commit(flaky.rid, events=[{**EV, "run_id": flaky.rid}])
    assert committer.unavailable and down == [flaky.rid] and len(set(flaky.ids)) == 1
    with pytest.raises(StateUnavailable):  # while down, nothing is tried
        await committer.commit(flaky.rid, run_fields={"status": "paused"})
    tried = len(flaky.ids)
    await asyncio.sleep(0.1)
    assert len(flaky.ids) == tried  # probing only
    flaky.fail_next, flaky.down = 0, False
    await wait_until(lambda: _value(recovered), lambda r: len(r) == 2)
    assert recovered[0] == (flaky.rid, [{"n": 1}], [1]) and recovered[1][2] == []
    assert not committer.unavailable and len(set(flaky.ids)) == 2
    assert (await flaky.run_get(flaky.rid))["status"] == "paused"
    await committer.aclose()


async def _value(v):
    return v


async def test_what_retrying_cannot_mend_is_raised_at_once(flaky):
    real, calls = flaky.commit, []

    async def too_large(commit_id, run_id, **kwargs):
        calls.append(commit_id)
        raise StateError("TOO_LARGE", "big")

    flaky.commit = too_large
    committer = _committer(flaky)
    with pytest.raises(StateError) as caught:
        await committer.commit(flaky.rid)
    assert caught.value.code == "TOO_LARGE" and len(calls) == 1 and not committer.unavailable


async def test_child_events_are_stored_with_their_run(flaky):
    committer = _committer(flaky)
    await committer.commit(flaky.rid, events=[{**EV, "run_id": "child"}])
    assert (await flaky.events_read(flaky.rid, 0))[0]["data"] == {"n": 1, "_run_id": "child"}
