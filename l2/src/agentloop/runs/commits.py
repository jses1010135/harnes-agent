"""What is common to all that changes a run: its events, its commits and its status, up to
the end of the run. The lowest layer of the RunManager.

An event is published only with the seq its commit gave it, so a client never sees one the
store does not have.

In an outage the committer keeps the commits. One that gives the run a status it rests in
(completed, awaiting_approval, paused, failed) says all there is to say; after any other
the run is paused as state_unavailable, by a commit kept behind it. Recovery only sends
the queue: no status is added to it afterwards, except failed when a commit is refused.

A child run (runs/children.py) commits under two ids: its fields and checkpoints under its
own, its events in its root's log (D9).

Whatever reads a run's status and then changes it holds the run's lock. Any status in which a
run rests or is about to, other than awaiting_approval, voids the approvals not used.
"""

import asyncio
import logging
from collections.abc import Sequence
from weakref import WeakValueDictionary

from agentloop.events import EventHub
from agentloop.loop.checkpointer import CommitCheckpointer
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import ACTIVE_STATUSES, TRANSIENT, Event
from agentloop.runs.committer import StepCommitter
from agentloop.runs.run import Run
from agentloop.sessions import now

log = logging.getLogger(__name__)

TOO_LARGE_DETAIL = "state too large"
UNDER_WAY = ("queued", "running", "pausing")  # statuses a run does not rest in
# While a run has one of these, what the user approved still counts.
_KEEPS_APPROVALS = ("queued", "running", "awaiting_approval")
# Events that announce what a commit would have made true: void if it is refused.
_ANNOUNCEMENTS = ("run.status", "run.result", "approval.requested")
_OF_A_CHILD = ("run.status", "subagent.finished")  # the same, of a child's commit


def _still_true(run: Run, events: list[Event]) -> list[Event]:
    """The events of a refused commit that belong in the commit marking the failure. What a
    child announced is stored under the child's id, not refused."""
    return [ev for ev in events
            if ev["type"] not in _ANNOUNCEMENTS or ev["run_id"] != run.run_id]


def lost(message_kind: str) -> dict:
    """memory.error's data for a text L3 would not keep (D15): one of the user's, or a result."""
    return {"user_message_lost": message_kind != "result", "message_kind": message_kind}


def refusal(error: StateError) -> str:
    return TOO_LARGE_DETAIL if error.code == "TOO_LARGE" else f"state error: {error}"


def error_detail(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:500]


class RunCommits:
    def __init__(self, services):
        self._services = services
        self._store = services.store
        self._hub: EventHub = services.events
        self._config = services.config
        self.committer = StepCommitter(
            self._store, self._on_unavailable, self._on_recovered, on_refused=self._on_refused)
        self.checkpointer = CommitCheckpointer(self._store, retrying=self.committer.retrying)
        self._runs: dict[str, Run] = {}  # the runs not ended
        self._summaries: set[asyncio.Task] = set()  # results being put in L3's memory
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def _lock(self, id: str) -> asyncio.Lock:
        """The lock of a session or a run; it lasts as long as someone holds or awaits it.
        A run's is taken before its session's."""
        return self._locks.setdefault(id, asyncio.Lock())

    # -- events and commits

    def _event(self, run: Run, type: str, data: dict) -> Event:
        return Event(seq=None, run_id=run.run_id, type=type, ts=now(), data=data)

    def _add(self, run: Run, type: str, data: dict) -> None:
        """An event for the step's commit."""
        run.pending.append(self._event(run, type, data))

    async def _emit(self, run: Run, type: str, data: dict) -> None:
        """LoopDeps.emit: a fragment goes out now, anything else with its step."""
        ev = self._event(run, type, data)
        if TRANSIENT(ev):
            self._hub.publish(run.root_id, ev)
            return
        if type == "progress":
            ev["data"] = data = {**data, "current": data.get("current", run.usage.steps + 1)}
            run.progress = data
        run.pending.append(ev)

    async def _announce(self, run: Run, calls_made: bool) -> None:
        """LoopDeps.announce: a commit in the middle of a node, without a checkpoint. If the
        node is run again its calls are announced again."""
        try:
            async with self._lock(run.run_id):
                await self._commit(run, {"progress": run.progress})
        except StateUnavailable:
            run.tools_broken_off = run.tools_broken_off or calls_made
            raise

    async def _commit(
        self, run: Run, fields: dict | None = None, cp: dict | None = None,
        events: list[Event] | None = None,
    ) -> None:
        """The fields and events in one commit, then the events published. Without events,
        those of the step."""
        if run.parent is not None:
            await self._commit_child(run, fields or {}, cp)
            return
        of_step = events is None
        if of_step:
            events, run.pending = run.pending, []
        try:
            seqs = await self._send(run, fields, cp, events)
        except StateUnavailable:
            raise  # kept
        except Exception:
            if of_step:
                run.pending = self._left_of(run, events) + run.pending
            raise
        for ev, seq in zip(events, seqs):
            self._hub.publish(run.root_id, {**ev, "seq": seq})

    async def _send(
        self, run: Run, fields: dict | None, cp: dict | None, events: Sequence[Event] = ()
    ) -> list[int]:
        """One commit under the run's own id."""
        try:
            seqs = await self.committer.commit(run.run_id, run_fields=fields, events=events, cp=cp)
        except StateUnavailable:  # kept: _on_recovered or _on_refused hears of it
            run.kept += 1
            run.unsaved.update(fields or {})
            run.record.update(fields or {})
            raise
        run.record.update(fields or {})
        return seqs

    async def _commit_child(self, run: Run, fields: dict, cp: dict | None) -> None:
        """What the child is now, under its id; then its step's events in the root's log, with
        the root's usage, which has the child's in it. If one of the two is refused, the events
        that are true all the same are left for the commit marking the failure."""
        events, run.pending = run.pending, []
        kept = None
        try:
            try:
                await self._send(run, fields, cp)
            except StateUnavailable as error:
                kept = error  # the events have to be kept behind it
            if events:
                async with self._lock(run.root_id):  # as the root's requests commit too
                    await self._commit(
                        run.parent, {"usage": run.parent.usage.to_dict()}, events=events)
        except StateUnavailable:
            raise  # kept
        except Exception:
            run.pending = [ev for ev in events if ev["type"] not in _OF_A_CHILD] + run.pending
            raise
        if kept is not None:
            raise kept

    @staticmethod
    def _left_of(run: Run, events: list[Event]) -> list[Event]:
        """_still_true, for a run whose commit is refused. The approvals it asked for in
        that commit are not asked for."""
        run.approvals.withdraw([ev["data"]["approval_id"] for ev in events
                                if ev["type"] == "approval.requested"])
        return _still_true(run, events)

    def _void(self, run: Run) -> list[Event]:
        """Void the approvals not used: approval.resolved for each (D10)."""
        return [self._event(run, "approval.resolved", {
            "approval_id": approval_id, "run_id": run.run_id, "decision": "void",
            "by": "system"}) for approval_id in run.approvals.void()]

    async def _set_status(
        self, run: Run, status: str, reason: str | None = None, *, cp: dict | None = None,
        detail: str | None = None, fields: dict | None = None,
        events: list[Event] | None = None, void: bool = False, then: Sequence[Event] = (),
    ) -> None:
        """Given events, a request's commit: the step's under way are left to the step.
        void: the approvals not used are void, whatever the status. then: events to follow
        the run.status."""
        approvals = run.approvals.saved()
        # Void before the commit, not after: nothing may be run on them meanwhile.
        voided = self._void(run) if void or status not in _KEEPS_APPROVALS else []
        data = {"status": status, "pause_reason": reason}
        if detail is not None:
            data["detail"] = detail
        event = self._event(run, "run.status", data)
        of_request = events is not None
        if of_request:
            events = [*voided, *events, event, *then]
        else:
            run.pending += [*voided, event, *then]
        fields = {"status": status, "pause_reason": reason, **run.approvals.fields(),
                  **(fields or {})}
        if status not in ACTIVE_STATUSES:  # long, and of no more use
            fields["tools"] = None
            if run.parent is None:
                fields["system_prompt"] = None
        try:
            await self._commit(run, fields, cp, events)
        except StateUnavailable:
            raise  # kept
        except Exception:
            if of_request:  # it has not happened
                run.approvals.restore(approvals)
            raise
        if run.parent is None:
            await self._services.sessions.publish(run.session_id)

    # -- what the committer reports

    def _on_unavailable(self, root_run_id: str) -> None:
        log.warning("the state store is unavailable; new runs are refused until it is back")

    async def _on_recovered(self, root_run_id: str, events: list[Event], seqs: list[int]) -> None:
        for ev, seq in zip(events, seqs):
            self._hub.publish(root_run_id, {**ev, "seq": seq})
        run = self._runs.get(root_run_id)
        if run is None:  # something about a run that has ended
            self._hub.finish(root_run_id)
            return
        run.kept -= 1
        if run.kept == 0:
            run.unsaved = {}
            await self._services.sessions.publish(run.session_id)
            if run.status not in ACTIVE_STATUSES:
                await self._ended(run)

    async def _on_refused(self, root_run_id: str, events: list[Event], error: StateError) -> None:
        """The store will not take a kept commit; the run's later ones went with it."""
        run = self._runs.get(root_run_id)
        if run is None:
            return
        await self._cancel(run)  # it only waited to go on, or a child of it was at work
        async with self._lock(run.run_id):
            run.kept, run.unsaved = 0, {}
        await self._end_children(run)
        async with self._lock(run.run_id):
            if run.status != "failed":
                run.pending = self._left_of(run, events) + run.pending
                await self._failed(run, refusal(error))
            elif run.bare_failure:
                log.error("run %s: its failure cannot be stored: %s", run.run_id, error)
                await self._ended(run)
            else:
                run.bare_failure, run.pending = True, []
                await self._failed(run, run.record["detail"])

    async def _end_children(self, run: Run) -> None:
        """End those a cancelled task has left (runs/children.py)."""

    @staticmethod
    async def _cancel(run: Run) -> None:
        if run.task is not None and not run.task.done():
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)

    # -- where a run rests or ends

    async def _pause(self, run: Run, reason: str, *, cp: dict | None = None,
                     detail: str | None = None, fields: dict | None = None) -> None:
        run.usage.stop()
        await self._set_status(run, "paused", reason, cp=cp, detail=detail, fields={
            "usage": run.usage.to_dict(), "detail": detail, **(fields or {})})

    async def _at_limit(self, run: Run, reason: str, cp: dict | None) -> None:
        self._add(run, "limit.reached", {"kind": reason.removeprefix("limit_")})
        await self._pause(run, reason, cp=cp)

    async def _outage(self, run: Run) -> None:
        """Pause a run the store went away from, unless what it last committed, kept or
        not, already is where it rests."""
        # As after a crash: of the turn's calls some may have run, and no result is stored.
        fields = {"cut_off": True} if run.tools_broken_off else None
        run.tools_broken_off = False
        if run.status not in UNDER_WAY:
            return
        try:
            await self._pause(run, "state_unavailable", fields=fields)
        except StateUnavailable:
            pass  # kept, behind the commit that failed
        except StateError as error:
            await self._failed(run, refusal(error))

    async def _completed(self, run: Run, final: str | None, cp: dict) -> None:
        text = final or ""
        self._add(run, "run.result", {"text": text})
        await self._set_status(run, "completed", cp=cp,
                               fields={"result": text, "usage": run.usage.to_dict(),
                                       "summary_left": bool(text.strip())})
        await self._ended(run)

    async def _failed(self, run: Run, detail: str) -> None:
        """If the commit is refused, once more without the step's events: a run the store
        has as running would block its session."""
        while True:
            try:
                await self._set_status(run, "failed", detail=detail,
                                       fields={"detail": detail, "usage": run.usage.to_dict()})
                break
            except StateUnavailable:
                return  # kept: the run ends once it is sent
            except Exception as error:
                log.error("run %s: its failure is refused: %s", run.run_id, error)
                if run.bare_failure:
                    break
                run.bare_failure, run.pending = True, []
        await self._ended(run)

    async def _ended(self, run: Run) -> None:
        """The run is over and stored as such. Does its work once."""
        if self._runs.pop(run.run_id, None) is None:
            return
        if run.parent is not None:  # its thread goes with the root's, if that is aborted
            return
        self._hub.finish(run.root_id)
        if run.status == "aborted":
            await self._delete_threads(run.record)
        if run.status == "completed":
            self._services.sessions.start_auto_title(run.session_id, run.record["prompt"])
            if run.record.get("summary_left"):
                task = asyncio.create_task(self._summarise(run))
                self._summaries.add(task)
                task.add_done_callback(self._summaries.discard)

    async def _summarise(self, run: Run) -> None:
        try:
            async with self._summary_lock(run.run_id):
                await self._keep_summary(run)
        except StateUnavailable as error:
            log.warning("run %s: its summary is left to the next recovery: %s",
                        run.run_id, error)

    def _summary_lock(self, run_id: str) -> asyncio.Lock:
        """Held from the look at whether a run's summary is left until that is settled."""
        return self._lock(f"summary:{run_id}")

    async def _keep_summary(self, run: Run) -> None:
        """Under its _summary_lock: put the result of a completed run in L3's memory, once.
        summary_left is in the record from its last commit until that is done, or refused for
        good. If the store goes away (StateUnavailable) or the process ends before, the next
        recover() sees to it."""
        kept = await self._services.sessions.save_result(
            run.session_id, run.run_id, run.record["result"])
        events = [] if kept else [self._event(run, "memory.error", lost("result"))]
        try:
            await self._commit(run, {"summary_left": False}, events=events)
        except StateUnavailable:
            raise  # kept
        except Exception as error:
            log.warning("run %s: not stored that its summary is dealt with: %s",
                        run.run_id, error)
        finally:
            self._hub.finish(run.root_id)  # as before: an event may have been published

    async def _delete_threads(self, record: dict) -> None:
        """Those of an aborted run and of its children. What cannot be deleted now is left
        to recover()."""
        run, left = Run(record), False
        runs = [run]
        try:
            runs += [Run(r) for r in await self._store.run_list(run.session_id)
                     if r.get("parent_run_id") == run.run_id]
        except Exception as error:  # the run is over all the same
            log.warning("run %s: its children are not known: %s", run.run_id, error)
            left = True
        for thread in [thread for r in runs for thread in r.loop_history]:
            try:
                await self.checkpointer.adelete_thread(thread["thread_id"])
            except Exception as error:
                log.warning("thread %s is not deleted: %s", thread["thread_id"], error)
                left = True
        if not left:
            try:
                await self.committer.commit(run.run_id, run_fields={"threads_left": False})
            except Exception as error:  # kept, or deleted again later: no harm
                log.warning("run %s: not stored that its threads are gone: %s",
                            run.run_id, error)
