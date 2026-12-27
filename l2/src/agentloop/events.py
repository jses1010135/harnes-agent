"""The event hub: what a run's SSE stream and the global session stream are fed from.

A run's events form one log, the root run's: a child run's events are in it too, numbered
with it and carrying the child's id (D9). The store keeps only {seq, type, ts, data}, so
whoever commits an event builds that record with to_stored().
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass

from agentloop.mcp.state_store import StateNotFound, StateStore
from agentloop.models import ACTIVE_STATUSES, Event

logger = logging.getLogger(__name__)

_CHILD = "_run_id"  # where a stored event keeps the id of the child run it is about
_PAGE = 500


def to_stored(root_run_id: str, ev: Event) -> dict:
    """The record to commit to the root run for an event."""
    data = ev["data"]
    if ev["run_id"] != root_run_id:
        data = {**data, _CHILD: ev["run_id"]}
    return {"type": ev["type"], "ts": ev["ts"], "data": data}


def _from_stored(root_run_id: str, record: dict) -> Event:
    data = dict(record["data"])
    run_id = data.pop(_CHILD, root_run_id)
    return Event(
        seq=record["seq"], run_id=run_id, type=record["type"], ts=record["ts"], data=data)


def _says_over(ev: Event) -> bool:
    return ev["type"] == "run.status" and ev["data"].get("status") not in ACTIVE_STATUSES


@dataclass(frozen=True)
class _NoMoreOf:
    """In a root run's listeners' queues: the child's last event will not come."""

    run_id: str


class _Listener:
    """One subscriber's bounded queue. Overflowing it closes the subscriber for good."""

    def __init__(self, size: int):
        self._size = size
        self._items: deque = deque()
        self._wake = asyncio.Event()
        self.closed = False

    def put(self, item) -> None:
        if len(self._items) >= self._size:
            self.closed = True
            self._items.clear()
        else:
            self._items.append(item)
        self._wake.set()

    async def get(self):
        """The next item, or None once closed."""
        while not (self._items or self.closed):
            self._wake.clear()
            await self._wake.wait()
        return None if self.closed else self._items.popleft()


class EventHub:
    """Fans events out to live subscribers and keeps each run's latest for replay.

    A subscriber that falls queue_size events behind is closed rather than waited for: its
    client reconnects with Last-Event-ID and reads what it missed.
    """

    def __init__(self, store: StateStore, cache_size: int = 1000, queue_size: int = 1000):
        self._store = store
        self.cache_size = cache_size
        self._queue_size = queue_size
        self._caches: dict[str, dict[int, Event]] = {}
        self._latest: dict[str, int] = {}  # the highest seq published of each log
        # Keyed by root run id; None holds the subscribers of the session stream.
        self._listeners: dict[str | None, set[_Listener]] = {}
        self._finished: set[str] = set()  # terminal runs whose cache goes with their listeners
        # Child runs whose last event is still to come, with their roots.
        self._children: dict[str, str] = {}

    def listener_count(self, root_run_id: str | None = None) -> int:
        """Live subscribers of a root run, or of the session stream."""
        return len(self._listeners.get(root_run_id, ()))

    def publish(self, root_run_id: str, ev: Event) -> None:
        """Never blocks. An event with a seq must be committed already."""
        if ev["seq"] is not None:
            cache = self._caches.setdefault(root_run_id, {})
            cache[ev["seq"]] = ev
            while len(cache) > self.cache_size:
                del cache[min(cache)]  # not the first put: publishing can be out of order
            self._latest[root_run_id] = max(ev["seq"], self._latest.get(root_run_id, 0))
            if _says_over(ev):
                self._children.pop(ev["run_id"], None)
        self._send(root_run_id, ev)

    def finish(self, root_run_id: str) -> None:
        """The run has ended: its cache is dropped once nobody is listening. Its events
        are read from the store from then on."""
        self._finished.add(root_run_id)
        for child in [c for c, root in self._children.items() if root == root_run_id]:
            self.child_ended(child)
        if not self._listeners.get(root_run_id):
            self._forget(root_run_id)

    def reopen(self, root_run_id: str) -> None:
        """The run goes on after all (resumed): keep its cache again."""
        self._finished.discard(root_run_id)

    def child_started(self, root_run_id: str, run_id: str) -> None:
        """Before the child's first event."""
        self._children[run_id] = root_run_id

    def child_ended(self, run_id: str) -> None:
        """No event of the child is still to come: its subscribers' streams end. Known without
        this once the one that says it is over is published."""
        root = self._children.pop(run_id, None)
        if root is not None:
            self._send(root, _NoMoreOf(run_id))

    async def stored(self, root_run_id: str) -> list[Event]:
        """The whole log."""
        events, page = [], True
        while page:
            page = await self._store.events_read(
                root_run_id, events[-1]["seq"] if events else 0, _PAGE)
            events += [_from_stored(root_run_id, record) for record in page]
        return events

    async def _is_over(self, child_run_id: str) -> bool:
        """Whether the child will have no more events."""
        if child_run_id in self._children:
            return False
        run = await self._store.run_get(child_run_id)
        return run is None or run["status"] not in ACTIVE_STATUSES

    def _forget(self, root_run_id: str) -> None:
        self._finished.discard(root_run_id)
        self._caches.pop(root_run_id, None)
        self._latest.pop(root_run_id, None)

    def cached_runs(self) -> set[str]:
        return set(self._caches)

    def publish_session(self, summary: dict) -> None:
        self._send(None, summary)

    def _send(self, key: str | None, item) -> None:
        for listener in list(self._listeners.get(key, ())):
            listener.put(item)
            if listener.closed:
                logger.warning("closing a subscriber that fell behind")
                self._remove(key, listener)

    @contextlib.contextmanager
    def _listen(self, key: str | None):
        listener = _Listener(self._queue_size)
        self._listeners.setdefault(key, set()).add(listener)
        try:
            yield listener
        finally:
            self._remove(key, listener)

    def _remove(self, key: str | None, listener: _Listener) -> None:
        listeners = self._listeners.get(key)
        if listeners is None:
            return
        listeners.discard(listener)
        if not listeners:
            del self._listeners[key]
            if key in self._finished:
                self._forget(key)

    async def _root_of(self, run_id: str) -> str:
        while True:
            run = await self._store.run_get(run_id)
            if run is None:
                raise StateNotFound(f"no run: {run_id}")
            if not run.get("parent_run_id"):
                return run_id
            run_id = run["parent_run_id"]

    async def _stored_after(self, root: str, seq: int) -> AsyncIterator[Event]:
        """Every event of the log after seq: from the cache while it has the next one,
        otherwise from the store."""
        while True:
            cached = self._caches.get(root, {}).get(seq + 1)
            if cached is not None:
                seq += 1
                yield cached
                continue
            latest = self._latest.get(root)
            if latest is not None and seq >= latest:
                return  # nothing published is left; a later commit arrives live
            page = await self._store.events_read(root, seq, _PAGE)
            if not page:
                return
            for record in page:
                seq = record["seq"]
                yield _from_stored(root, record)

    async def subscribe(self, run_id: str, after_seq: int = 0) -> AsyncIterator[Event]:
        """The run's events after after_seq, then the live ones, without repeats or gaps.

        Transient events are only passed on live. A child run gets its own events out of the
        root's log, and ends with its run.status that says it is over. Otherwise it ends only
        if this subscriber falls behind; close it to unsubscribe.
        """
        root = await self._root_of(run_id)
        child = run_id != root

        def wanted(ev: Event) -> bool:
            return not child or ev["run_id"] == run_id

        def ends(ev: Event) -> bool:
            return child and _says_over(ev)

        last = after_seq
        # Listening starts before the log is read, so nothing falls between the two.
        with self._listen(root) as listener:
            over = child and await self._is_over(run_id)  # before the log is read
            async for ev in self._stored_after(root, last):
                last = ev["seq"]
                if wanted(ev):
                    yield ev
                    if ends(ev):
                        return
            if over:  # and the event that says so was seen, or was never stored
                return
            while (ev := await listener.get()) is not None:
                if isinstance(ev, _NoMoreOf):
                    if ev.run_id == run_id:
                        return
                    continue
                seq = ev["seq"]
                if seq is not None:
                    if seq <= last:
                        continue
                    # Commits to one log can be published out of order: the ones before
                    # this are in the store already.
                    if seq > last + 1:
                        async for missed in self._stored_after(root, last):
                            last = missed["seq"]
                            if wanted(missed):
                                yield missed
                                if ends(missed):
                                    return
                        if seq <= last:
                            continue
                    last = seq
                if wanted(ev):
                    yield ev
                    if ends(ev):
                        return

    async def subscribe_sessions(self) -> AsyncIterator[dict]:
        """A summary of every session, then each one published."""
        with self._listen(None) as listener:
            for summary in await self._store.session_list():
                yield summary
            while (summary := await listener.get()) is not None:
                yield summary
