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


# -- recovery that does not go straight through

def _event(rid, n=1):
    return {**EV, "run_id": rid, "data": {"n": n}}


async def _keep(committer, store, rid, **kwargs):
    """A commit that fails for good and is kept."""
    store.down, store.fail_next = True, 100
    with pytest.raises(StateUnavailable):
        await committer.commit(rid, **kwargs)


async def _up_again(store):
    store.down, store.fail_next = False, 0


async def _recovered(committer):
    async def unavailable():
        return committer.unavailable

    await wait_until(unavailable, lambda down: not down, timeout=2)


async def test_an_outage_during_the_callbacks_is_recovered_from_too(flaky):
    seen = []

    async def on_recovered(run_id, events, seqs):
        seen.append(seqs)
        if len(seen) == 1:  # the store goes again while the first commit is reported
            await _keep(committer, flaky, flaky.rid, events=[_event(flaky.rid, 2)])

    committer = _committer(flaky, on_recovered=on_recovered)
    await _keep(committer, flaky, flaky.rid, events=[_event(flaky.rid)])
    await _up_again(flaky)
    await wait_until(lambda: _value(seen), lambda s: len(s) == 1)
    await asyncio.sleep(0.05)
    await _up_again(flaky)
    await _recovered(committer)
    assert seen == [[1], [2]]
    assert await committer.commit(flaky.rid, events=[_event(flaky.rid, 3)]) == [3]
    await committer.aclose()


async def test_an_unexpected_error_does_not_end_the_probing(flaky):
    committer = _committer(flaky)
    await _keep(committer, flaky, flaky.rid, events=[_event(flaky.rid)])
    real, errors = flaky.commit, [RuntimeError("one"), RuntimeError("two")]

    async def odd(commit_id, run_id, **kwargs):
        if errors:
            raise errors.pop()
        return await real(commit_id, run_id, **kwargs)

    flaky.commit = odd
    await _up_again(flaky)
    await _recovered(committer)
    assert [e["seq"] for e in await flaky.events_read(flaky.rid, 0)] == [1]
    await committer.aclose()


async def test_a_refused_kept_commit_is_reported_and_blocks_no_other_run(flaky):
    sid = (await flaky.run_get(flaky.rid))["session_id"]
    other = await flaky.run_create({"session_id": sid, "status": "running"})
    refused, sent = [], []

    async def on_refused(run_id, events, error):
        refused.append((run_id, [e["data"]["n"] for e in events], error.code))

    async def on_recovered(run_id, events, seqs):
        sent.append(run_id)

    committer = StepCommitter(flaky, lambda run_id: None, on_recovered, on_refused=on_refused,
                              retry_delays=(), probe_seconds=0.02)
    await _keep(committer, flaky, flaky.rid, events=[_event(flaky.rid)])
    await _keep(committer, flaky, other, events=[_event(other)])
    await _keep(committer, flaky, flaky.rid, events=[_event(flaky.rid, 2)])
    real = flaky.commit

    async def too_large(commit_id, run_id, **kwargs):
        if run_id == flaky.rid:
            raise StateError("TOO_LARGE", "big")
        return await real(commit_id, run_id, **kwargs)

    flaky.commit = too_large
    await _up_again(flaky)
    await _recovered(committer)
    # What came after the refused commit goes with it: the run's log must not skip a step.
    assert refused == [(flaky.rid, [1, 2], "TOO_LARGE")] and sent == [other]
    await committer.aclose()
