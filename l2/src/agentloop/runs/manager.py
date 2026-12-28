"""The RunManager: creates runs, and stops, resumes, edits and aborts them, takes the user's
decisions on approvals, and recovers runs after a restart (D6, D10, D11, D13, D15, D16).

It is built in layers, each a class in a module that knows only those below it:
run.py (Run, one run's record) < commits.py (events, commits, statuses) < threads.py (graphs
and their input) < driver.py (the run's task, steps, the Router) < children.py (sub-agents) <
this one (the requests).

A turn's approvals (loop/approvals.py) are collected here, and the graph is given them all
in one resume when the last is decided: LangGraph keeps every resume value with the
checkpoint, so one given early would count again later. Any status in which a run rests or
is about to, other than awaiting_approval, voids those not used.
"""

import asyncio
import contextlib
import functools
import logging
from collections.abc import AsyncIterator

from agentloop.loop.approvals import PENDING
from agentloop.loop.state import perhaps_run
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import (
    ACTIVE_STATUSES, ApiError, ApprovalIn, CreateRun, EditIn, Event, ResumeIn, shown)
from agentloop.runs.commits import UNDER_WAY, error_detail, lost
from agentloop.runs.children import RunChildren
from agentloop.runs.committer import PROBE_SECONDS
from agentloop.runs.limits import Limits, Usage
from agentloop.runs.run import Run
from agentloop.runs.threads import StoredArgsError

log = logging.getLogger(__name__)

AUTO = "auto"  # the loop's name in a request that leaves it to the Router
# What a run cannot be once the process that had it is gone (D16).
_INTERRUPTED = (*UNDER_WAY, "awaiting_approval")
# In how many sessions recover() looks for what ended runs have left undone: the listing of a
# session's runs holds every result in full.
_SESSIONS_LOOKED_AT = 50


def _to_the_end(request):
    """A request that is finished even if the one who waits for it is cancelled: given up in
    the middle of its commit, the run in memory and in the store would not agree."""
    @functools.wraps(request)
    async def run(self, *args, **kwargs):
        task = asyncio.create_task(request(self, *args, **kwargs))
        self._requests.add(task)
        task.add_done_callback(self._requests.discard)
        return await asyncio.shield(task)

    return run


class RunManager(RunChildren):
    def __init__(self, services):
        super().__init__(services)
        self._requests: set[asyncio.Task] = set()  # requests being served
        self.recover_seconds = PROBE_SECONDS  # between tries, while the state store is down
        self._recovery: asyncio.Task | None = None
        self._leftovers: asyncio.Task | None = None  # what ended runs have left undone

    # -- creating

    @_to_the_end
    async def create(self, session_id: str, body: CreateRun) -> dict:
        if self.committer.unavailable:
            raise ApiError(503, "the state store is unavailable")
        routed = body.loop in (None, AUTO)
        spec = self._loop(None if routed else body.loop)
        if routed and body.graph_args:
            raise ApiError(422, "graph_args need a loop that takes them")
        args = self._graph_args(spec, body.graph_args)
        try:
            # Check and create under one lock: of two at once, only one is created.
            async with self._lock(session_id):
                if await self._store.session_get(session_id) is None:
                    raise ApiError(404, f"no session: {session_id}")
                active = await self._store.run_list(session_id, sorted(ACTIVE_STATUSES))
                for record in active:
                    if record.get("parent_run_id") is None:
                        id = record["run_id"]
                        status = (self._runs[id] if id in self._runs else Run(record)).status
                        raise ApiError(409, f"the session has an active run: {id} ({status})")
                fields = {
                    "session_id": session_id, "status": "queued",
                    "loop": None if routed else spec.name, "route": routed,
                    "prompt": body.prompt, "graph_args": args,
                    "limits": Limits.of(self._config.limits, body.limits).to_dict(),
                    "usage": Usage().to_dict(),
                }
                run_id = await self._store.run_create(fields)
                run = Run({**fields, "run_id": run_id, "parent_run_id": None,
                            "pause_reason": None})
                self._runs[run_id] = run
        except StateUnavailable as error:
            raise ApiError(503, error.message) from None
        async with self._lock(run_id):
            if run.status != "queued":  # found and stopped already
                return run.summary
            await self._services.sessions.title_from(session_id, body.prompt)
            if not await self._services.sessions.save_instruction(
                    session_id, run_id, body.prompt, "prompt"):
                self._add(run, "memory.error", lost("prompt"))
            try:
                chosen = [] if routed else [self._event(run, *self._selected(spec.name))]
                await self._set_status(run, "queued", then=chosen, fields={
                    "thread_id": run.thread_id, "loop_history": run.loop_history})
            except StateError as error:  # the run is there: it is paused if this stays so
                log.warning("run %s: its queued status is not stored yet: %s", run_id, error)
            except Exception as error:  # nothing will drive the run: it must not stay active
                await self._failed(run, error_detail(error))
                raise
            self._start(run)
        return {"run_id": run_id, "status": "queued"}

    # -- requests to a run

    @contextlib.asynccontextmanager
    async def _requested(self, run_id: str, *statuses: str) -> AsyncIterator[Run]:
        """The run, under its lock, if it is in one of statuses (any, if none are given):
        else 409. A 503 says that nothing was done; a request whose own commit is kept by
        the committer is done."""
        async with self._lock(run_id):
            if self.committer.unavailable:
                raise ApiError(503, "the state store is unavailable")
            run = self._runs.get(run_id) or await self._load(run_id)
            if run is None:
                raise ApiError(404, f"no run: {run_id}")
            if run.record.get("parent_run_id") is not None:
                raise ApiError(409, "a child run follows its root run")
            await self._settle_children(run)
            if statuses and run.status not in statuses:
                raise ApiError(409, f"the run is {run.status}")
            yield run

    async def _load(self, run_id: str) -> Run | None:
        """A run of an earlier process, under its lock. What it was doing then is over (D16)."""
        record = await self._store.run_get(run_id)
        if record is None:
            return None
        async with self._lock(record["session_id"]):  # it may just be being created
            if run_id in self._runs:
                return self._runs[run_id]
        run = Run(record)
        if run.status not in ACTIVE_STATUSES or record.get("parent_run_id") is not None:
            return run  # a child is settled with its root
        run.left_over, run.children_settled = None, False
        if run.status in _INTERRUPTED:
            await self._restarted(run)
        else:
            self._runs[run_id] = run
        return run

    async def _restarted(self, run: Run) -> None:
        fields = {}
        if run.status in ("running", "pausing"):
            fields["cut_off"] = True  # maybe in the middle of a tool
        self._runs[run.run_id] = run
        try:
            await self._set_status(run, "paused", "server_restart", fields=fields, events=[])
        except StateUnavailable:
            pass  # kept, and the run rests
        except Exception:
            del self._runs[run.run_id]
            raise

    async def _remember(self, run: Run, text: str, message_kind: str) -> None:
        """Keep what the user said in L3's memory (D15), once the run has it."""
        if await self._services.sessions.save_instruction(
                run.session_id, run.run_id, text, message_kind):
            return
        try:
            await self._commit(run, events=[self._event(run, "memory.error", lost(message_kind))])
        except Exception as error:  # kept, or not: the request is done either way
            log.warning("run %s: its memory.error is not stored yet: %s", run.run_id, error)

    @_to_the_end
    async def stop(self, run_id: str) -> dict:
        async with self._requested(
                run_id, "queued", "running", "pausing", "awaiting_approval") as run:
            at_work = run.status in ("running", "pausing")
            if run.status == "pausing" and run.record["pause_reason"] == "user_stop":
                raise ApiError(409, "the run is stopping already")
            queued = run.status == "queued"
            try:
                await self._set_status(
                    run, "pausing" if at_work else "paused", "user_stop", events=[])
            except StateUnavailable:
                pass  # kept
            if queued:  # only now: a run whose stop is refused still needs its task
                await self._cancel(run)
            return run.summary

    @_to_the_end
    async def edit(self, run_id: str, body: EditIn) -> dict:
        async with self._requested(run_id, "running", "pausing", "awaiting_approval") as run:
            edits = [*run.edits, body.prompt]
            if run.status == "awaiting_approval":  # its step has ended: it goes on at once
                cp = await self._add_edits(run, edits)
                await self._resumed(run, [], {"edits": edits, "edits_applied": len(edits)}, cp,
                                    void=True)
            else:
                try:
                    await self._set_status(run, "pausing", "edit_pending",
                                           fields={"edits": edits}, events=[])
                except StateUnavailable:
                    pass  # kept
            await self._remember(run, body.prompt, "edit")
            return run.summary

    @_to_the_end
    async def resume(self, run_id: str, body: ResumeIn) -> dict:
        async with self._requested(run_id, "paused") as run:
            # Without a loop in the request, a routing not done yet is still to be done.
            routed = body.loop == AUTO or (body.loop is None and run.to_route)
            spec = self._loop(run.loop if routed else body.loop or run.loop)
            if not routed and spec.name == run.record.get("loop"):
                try:
                    self._stored_args(run, spec)
                except StoredArgsError as error:  # another loop could still take over
                    await self._failed(run, str(error))
                    return run.summary
            edits = run.edits if body.edit_prompt is None else [*run.edits, body.edit_prompt]
            events: list[Event] = []
            fields: dict = {"edits": edits, "route": routed}
            if not routed:  # else they are applied once the loop is chosen
                fields["edits_applied"] = len(edits)
            cp = None
            if run.record.get("cut_off"):
                values = await self._thread_values(run)
                fields["cut_off"] = False
                found = perhaps_run(values, self._services.tools.needs_approval)
                fields["perhaps_run"] = [*(run.record.get("perhaps_run") or []), *found]
            if body.limits is not None:
                fields["limits"] = run.limits.replaced(body.limits).to_dict()
            if routed:
                pass  # by the run's task, as it goes on
            elif run.record.get("loop") is None:
                args = self._graph_args(spec, None)
                fields.update(run.first_loop(spec.name, args))
                events.append(self._event(run, *self._selected(spec.name)))
                if len(edits) > run.edits_applied:
                    cp = await self._add_edits(run, edits, fields.get("perhaps_run"), (spec, args))
            elif spec.name != run.loop:
                changed, cp = await self._other_loop(run, spec, edits)
                fields.update(changed)
                events.append(self._event(run, *self._selected(spec.name)))
            elif len(edits) > run.edits_applied:
                cp = await self._add_edits(run, edits, fields.get("perhaps_run"))
            await self._resumed(run, events, fields, cp)
            if body.edit_prompt is not None:
                await self._remember(run, body.edit_prompt, "resume_edit")
            return run.summary

    @_to_the_end
    async def approve(self, run_id: str, approval_id: str, body: ApprovalIn) -> dict:
        """The user's decision on one approval. The run goes on with the last of them."""
        async with self._requested(run_id) as run:
            state = run.approvals.state(approval_id)
            if state is None:
                raise ApiError(404, f"no approval: {approval_id}")
            if state != PENDING or run.status != "awaiting_approval":
                raise ApiError(409, "the approval is decided or void")
            data = {"approval_id": approval_id, "run_id": run.run_id,
                    "decision": body.decision, "by": "user"}
            if body.reason is not None:
                data["reason"] = body.reason
            event = self._event(run, "approval.resolved", data)
            run.approvals.decide(approval_id, body.decision, body.reason)
            try:
                if run.approvals.decided:
                    await self._resumed(run, [event], {}, None)
                else:
                    await self._commit(run, run.approvals.fields(), events=[event])
                    await self._services.sessions.publish(run.session_id)
            except StateUnavailable:
                pass  # kept
            except Exception:
                run.approvals.undecide(approval_id)
                raise
            return run.summary

    @_to_the_end
    async def abort(self, run_id: str) -> dict:
        async with self._requested(run_id, "paused") as run:
            try:
                await self._set_status(run, "aborted", events=[],
                                       fields={"threads_left": True})
            except StateUnavailable:
                pass  # kept: the run ends once it is sent
            else:
                await self._ended(run)
            return run.summary

    # -- after a restart

    async def recover(self) -> None:
        """Pause the runs an earlier process left unfinished (D16), and settle the children of
        those that can go on. While the state store is down it is tried again in the background.
        What runs that had ended left undone is then done in the background."""
        try:
            await self._recover_all()
        except StateUnavailable as error:
            log.warning("runs are recovered once the state store is there: %s", error)
        except Exception:
            log.exception("while recovering runs; trying again")
        else:
            return
        if self._recovery is None or self._recovery.done():
            self._recovery = asyncio.create_task(self._recover_later())

    async def _recover_later(self) -> None:
        while True:
            await asyncio.sleep(self.recover_seconds)
            if not await self._store.available():
                continue
            # The store is L3, whose tools were not to be had either: a run resumed from now
            # on is not to go without them.
            self._services.tools.retry_now()
            try:
                return await self._recover_all()
            except StateUnavailable:
                pass
            except Exception:
                log.exception("while recovering runs; trying again")

    async def _recover_all(self) -> None:
        # The paused ones last: they stay in the listing, which may not hold every run at once.
        for statuses in (_INTERRUPTED, ("paused",)):
            seen: set[str] = set()
            while found := [r["run_id"] for r in await self._store.run_list(None, list(statuses))
                            if r["run_id"] not in seen]:  # until there is nothing new
                for run_id in found:
                    seen.add(run_id)
                    try:
                        async with self._lock(run_id):
                            await self._recover_run(run_id)
                    except StateUnavailable:
                        raise
                    except Exception:
                        log.exception("run %s is not recovered", run_id)
        if self._leftovers is None or self._leftovers.done():
            self._leftovers = asyncio.create_task(self._finish_ended())

    async def _finish_ended(self) -> None:
        """In the latest sessions: write the summaries still to be written, and delete the
        threads of aborted runs. If the store goes away, the rest is left to the next
        recover(); if only one call gets no answer, just what that was about."""
        try:
            for session in (await self._store.session_list())[:_SESSIONS_LOOKED_AT]:
                await self._finish_ended_of(session["session_id"])
        except StateUnavailable as error:
            log.warning("what ended runs left is done at the next recovery: %s", error)
        except Exception:
            log.exception("what ended runs left is not looked for")

    async def _finish_ended_of(self, session_id: str) -> None:
        for status, mark, finish in (
                ("completed", "summary_left", self._recover_summary),
                ("aborted", "threads_left", self._delete_threads)):
            left = []
            async with self._passing_over(f"the {status} runs of session {session_id}"):
                left = [run for run in await self._store.run_list(session_id, [status])
                        if run.get(mark) and run.get("parent_run_id") is None]
            for record in left:
                async with self._passing_over(f"what run {record['run_id']} left"):
                    await finish(record)

    @contextlib.asynccontextmanager
    async def _passing_over(self, what: str):
        """An error that concerns only this is logged. StateUnavailable concerns the rest too,
        unless the store still answers: then it was this call that took too long."""
        try:
            yield
        except StateUnavailable as error:
            if not await self._store.available():
                raise
            log.warning("%s: left to the next recovery: %s", what, error)
        except Exception:
            log.exception("%s: not dealt with", what)

    async def _recover_summary(self, record: dict) -> None:
        """Of a run whose process ended before its summary was kept, if this one has not
        done it, or given it up, meanwhile."""
        async with self._summary_lock(record["run_id"]):
            record = await self._store.run_get(record["run_id"])
            if record is not None and record.get("summary_left"):
                await self._keep_summary(Run(record))

    async def _recover_run(self, run_id: str) -> None:
        run = self._runs.get(run_id) or await self._load(run_id)
        if run is None or run.parent is not None:  # deleted, or a child at work here
            return
        root_id = run.record.get("parent_run_id")
        if root_id is None:
            await self._settle_children(run)
        elif run.status in ACTIVE_STATUSES:
            async with self._lock(root_id):  # after the child's, as for its commits
                root = self._runs.get(root_id) or await self._load(root_id)
                if root is not None and root.status in ACTIVE_STATUSES:
                    await self._settle_children(root)
                else:
                    await self._end_left_over(run)

    # -- reading

    async def get(self, run_id: str) -> dict:
        run = self._runs.get(run_id)
        try:
            record = await self._store.run_get(run_id)
            if record is None:
                raise ApiError(404, f"no run: {run_id}")
            children = [self._as_known(r) for r in await self._store.run_list(record["session_id"])
                        if r.get("parent_run_id") == run_id]
        except StateUnavailable as error:
            if run is None or run.left_over is None or any(
                    child.status in ACTIVE_STATUSES for child in run.left_over):  # not at work
                raise ApiError(503, error.message) from None
            return {"run": shown(run.record), "children": [
                shown(child.record) for child in [*run.left_over, *run.children]]}
        return {"run": self._as_known(record), "children": children}

    def _as_known(self, record: dict) -> dict:
        """A stored record as it is shown, with what the committer still has to send."""
        run = self._runs.get(record["run_id"])
        return shown(record if run is None else {**record, **run.unsaved})

    # -- the end

    async def wait_idle(self) -> None:
        """Until no run's task is working, and nothing of ended runs is being done (tests)."""
        while tasks := [*self._tasks, *self._summaries, *(
                [self._leftovers] if self._leftovers and not self._leftovers.done() else [])]:
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0)  # gather does not yield for tasks done already

    async def shutdown(self) -> None:
        """Stop every run where it is, committing nothing more: as the process ending."""
        await self.committer.aclose()  # first: a kept commit it sends can end a run
        # _recovery before _leftovers, which it may start: once cancelled it does not.
        tasks = [*self._tasks, *self._requests, *self._summaries,
                 *(t for t in (self._recovery, self._leftovers) if t is not None)]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
