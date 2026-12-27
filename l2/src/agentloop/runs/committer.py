"""One state_commit per step, retried under the same commit_id (D7).

A commit that still fails after its retries puts L2 in state-unavailable mode: the commit
is kept, the store is probed every probe_seconds, and once it answers the kept commits are
sent again, in order and with their own ids, and on_recovered is told of each.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from agentloop.events import to_stored
from agentloop.mcp.state_store import StateError, StateStore, StateUnavailable
from agentloop.models import Event

log = logging.getLogger(__name__)

RETRY_DELAYS = (0.5, 1.0, 2.0)
PROBE_SECONDS = 5.0


@dataclass
class _Commit:
    commit_id: str
    run_id: str
    run_fields: dict | None
    events: list[Event]
    cp: dict


class StepCommitter:
    def __init__(
        self, store: StateStore, on_unavailable: Callable[[str], None],
        on_recovered: Callable[[str, list[Event], list[int]], Awaitable[None]], *,
        retry_delays: Sequence[float] = RETRY_DELAYS, probe_seconds: float = PROBE_SECONDS,
    ):
        self._store = store
        self._on_unavailable = on_unavailable
        self._on_recovered = on_recovered
        self._retry_delays = retry_delays
        self._probe_seconds = probe_seconds
        self._kept: list[_Commit] = []
        self._probe: asyncio.Task | None = None
        self.unavailable = False

    async def commit(
        self, run_id: str, *, run_fields: dict | None = None, events: Sequence[Event] = (),
        cp: dict | None = None,
    ) -> list[int]:
        """The seqs of the events, which go into run_id's log. cp is a checkpointer's
        take(). Raises StateUnavailable once the retries are used up (the commit is kept
        and sent later), StateError for what retrying cannot mend."""
        commit = _Commit(str(uuid.uuid4()), run_id, run_fields, list(events), cp or {})
        if self.unavailable:
            self._keep(commit)
            raise StateUnavailable("the state store is unavailable; the commit is kept")
        for delay in (*self._retry_delays, None):
            try:
                return await self._send(commit)
            except StateUnavailable as error:
                if delay is None:
                    log.warning("commit %s for run %s failed: %s",
                                commit.commit_id, run_id, error)
                    self._keep(commit)
                    self.unavailable = True
                    self._on_unavailable(run_id)
                    raise
                await asyncio.sleep(delay)
        raise AssertionError("unreachable")

    async def _send(self, commit: _Commit) -> list[int]:
        return await self._store.commit(
            commit.commit_id, commit.run_id, run_fields=commit.run_fields,
            events=[to_stored(commit.run_id, ev) for ev in commit.events],
            checkpoint=commit.cp.get("checkpoint"), writes=commit.cp.get("writes", ()))

    def _keep(self, commit: _Commit) -> None:
        self._kept.append(commit)
        if self._probe is None or self._probe.done():
            self._probe = asyncio.create_task(self._recover())

    async def _recover(self) -> None:
        sent: list[tuple[_Commit, list[int]]] = []
        while self._kept:
            await asyncio.sleep(self._probe_seconds)
            if not await self._store.available():
                continue
            while self._kept:
                commit = self._kept[0]
                try:
                    seqs = await self._send(commit)
                except StateUnavailable:
                    break  # down again: probe on
                except StateError as error:
                    log.error("a kept commit for run %s cannot be sent: %s",
                              commit.run_id, error)
                else:
                    sent.append((commit, seqs))
                self._kept.pop(0)
        self.unavailable = False
        for commit, seqs in sent:
            try:
                await self._on_recovered(commit.run_id, commit.events, seqs)
            except Exception:
                log.exception("after resending a commit for run %s", commit.run_id)

    async def aclose(self) -> None:
        """Stop probing; kept commits are dropped, as at the end of the process."""
        if self._probe is not None:
            self._probe.cancel()
            await asyncio.gather(self._probe, return_exceptions=True)
