"""One state_commit per step, retried under the same commit_id (D7).

A commit that still fails after its retries puts L2 in state-unavailable mode: the commit
is kept, the store is probed every probe_seconds, and once it answers the kept commits are
sent again, in order and with their own ids. on_recovered is told of each as it is sent,
on_refused of one the store will not take. The mode ends when nothing is kept any more:
until then every new commit joins the end of the queue, so a run's commits stay in order.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from agentloop.events import to_stored
from agentloop.mcp.state_store import StateError, StateStore, StateUnavailable
from agentloop.models import Event

log = logging.getLogger(__name__)

RETRY_DELAYS = (0.5, 1.0, 2.0)
PROBE_SECONDS = 5.0
_MAX_ODD_FAILURES = 3  # then an unexpected error counts as a refusal

T = TypeVar("T")
OnRecovered = Callable[[str, list[Event], list[int]], Awaitable[None]]
OnRefused = Callable[[str, list[Event], StateError], Awaitable[None]]


@dataclass(eq=False)
class _Commit:
    commit_id: str
    run_id: str
    run_fields: dict | None
    events: list[Event]
    cp: dict
    odd_failures: int = 0


class StepCommitter:
    def __init__(
        self, store: StateStore, on_unavailable: Callable[[str], None],
        on_recovered: OnRecovered, *, on_refused: OnRefused | None = None,
        retry_delays: Sequence[float] = RETRY_DELAYS, probe_seconds: float = PROBE_SECONDS,
    ):
        self._store = store
        self._on_unavailable = on_unavailable
        self._on_recovered = on_recovered
        self._on_refused = on_refused
        self._retry_delays = retry_delays
        self._probe_seconds = probe_seconds
        self._kept: list[_Commit] = []
        self._probe: asyncio.Task | None = None
        self._closed = False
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
        try:
            return await self.retrying(lambda: self._send(commit))
        except StateUnavailable as error:
            log.warning("commit %s for run %s failed: %s", commit.commit_id, run_id, error)
            self._keep(commit)
            self.unavailable = True
            self._on_unavailable(run_id)
            raise

    async def retrying(self, call: Callable[[], Awaitable[T]]) -> T:
        """A call to the store, tried again as a commit is; once only while the store is known
        to be away."""
        for delay in () if self.unavailable else self._retry_delays:
            try:
                return await call()
            except StateUnavailable:
                await asyncio.sleep(delay)
        return await call()

    async def _send(self, commit: _Commit) -> list[int]:
        return await self._store.commit(
            commit.commit_id, commit.run_id, run_fields=commit.run_fields,
            events=[to_stored(commit.run_id, ev) for ev in commit.events],
            checkpoint=commit.cp.get("checkpoint"), writes=commit.cp.get("writes", ()))

    def _keep(self, commit: _Commit) -> None:
        self._kept.append(commit)
        if not self._closed and (self._probe is None or self._probe.done()):
            self._probe = asyncio.create_task(self._recover())

    async def _recover(self) -> None:
        while self._kept:
            await asyncio.sleep(self._probe_seconds)
            try:
                if await self._store.available():
                    await self._resend()
            except Exception:
                log.exception("while resending kept commits; probing on")
        # Nothing awaits between the last look at _kept and here, so no commit is missed.
        self.unavailable = False

    async def _resend(self) -> None:
        """Send what is kept, and what the callbacks add, until the store is down again."""
        waiting: set[str] = set()  # runs whose next commit failed oddly: tried next time
        while (commit := next((c for c in self._kept if c.run_id not in waiting), None)):
            try:
                seqs = await self._send(commit)
            except StateUnavailable:
                return
            except StateError as error:
                await self._refuse(commit, error)
            except Exception as error:
                log.exception("a kept commit for run %s failed oddly", commit.run_id)
                commit.odd_failures += 1
                if commit.odd_failures < _MAX_ODD_FAILURES:
                    waiting.add(commit.run_id)
                else:
                    await self._refuse(commit, StateError("INTERNAL", repr(error)))
            else:
                self._kept.remove(commit)
                await self._tell(commit.run_id, self._on_recovered, commit.events, seqs)

    async def _refuse(self, commit: _Commit, error: StateError) -> None:
        """Give up a commit and the run's later ones, which build on it."""
        log.error("a kept commit for run %s is refused: %s", commit.run_id, error)
        given_up = [c for c in self._kept if c.run_id == commit.run_id]
        self._kept = [c for c in self._kept if c.run_id != commit.run_id]
        if self._on_refused is not None:
            events = [ev for c in given_up for ev in c.events]
            await self._tell(commit.run_id, self._on_refused, events, error)

    @staticmethod
    async def _tell(run_id: str, callback, *args) -> None:
        try:
            await callback(run_id, *args)
        except Exception:
            log.exception("after a kept commit for run %s", run_id)

    async def aclose(self) -> None:
        """Stop probing; kept commits are dropped, as at the end of the process."""
        self._closed = True
        if self._probe is not None:
            self._probe.cancel()
            await asyncio.gather(self._probe, return_exceptions=True)
