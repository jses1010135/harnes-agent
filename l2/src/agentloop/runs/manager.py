"""The RunManager: creates runs, drives their graphs, commits each step, and stops, resumes,
edits and aborts them (D6, D7, D10, D11, D13, D15, D16).

Each run's graph runs in a task of its own, at most max_concurrent_runs at once. Every
node that completes is a step: its events, the run's usage and what the checkpointer holds
go into one commit, and only then are the events published. An event is published only
with the seq its commit gave it, so a client never sees one the store does not have.

In an outage the committer keeps the commits. One that gives the run a status it rests in
(completed, awaiting_approval, paused, failed) says all there is to say; after any other
the run is paused as state_unavailable, by a commit kept behind it. Recovery only sends
the queue: no status is added to it afterwards, except failed when a commit is refused.

Whatever reads a run's status and then changes it holds the run's lock: the requests, and
the run's own task at the end of each step and where it settles. A request to a run at work
only sets it to pausing; its task acts on that when the step under way has ended. What the
user adds to the prompt is kept in the record (edits) until the commit that holds the
checkpoint it has gone into (edits_applied), so no stop, outage or restart loses it or
applies it twice.

A turn's approvals (runs/approvals.py) are collected here, and the graph is given them all
in one resume when the last is decided: LangGraph keeps every resume value with the
checkpoint, so one given early would count again later. Any status in which a run rests or
is about to, other than awaiting_approval, voids those not used.

A run whose loop the Router is to choose has `route` in its record until the commit that
stores the choice, with loop.selected. The Router is asked in the run's task, before the
graph goes on; until then what the user adds is kept in edits only, as the thread it belongs
in is not known.
"""

import asyncio
import contextlib
import functools
import json
import logging
from collections.abc import AsyncIterator, Sequence
from typing import Any
from weakref import WeakValueDictionary

from langgraph.graph import END, START
from langgraph.types import Command, StateUpdate
from pydantic import ValidationError

from agentloop.config import LimitsConfig
from agentloop.events import EventHub
from agentloop.llm.client import LLMClient, LLMError, LLMRefusal, LLMResponse, Usage as LLMUsage
from agentloop.loop.checkpointer import CommitCheckpointer
from agentloop.loop.deps import LoopDeps
from agentloop.loop.registry import LoopSpec
from agentloop.loop.router import ROUTED, route
from agentloop.loop.state import answer_so_far, first_input, handover, perhaps_run
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import (
    ACTIVE_STATUSES, TRANSIENT, ApiError, ApprovalIn, CreateRun, EditIn, Event, ResumeIn)
from agentloop.runs import limits as run_limits
from agentloop.runs.approvals import PENDING, Approvals
from agentloop.runs.committer import PROBE_SECONDS, StepCommitter
from agentloop.runs.limits import Limits, Usage
from agentloop.sessions import now

log = logging.getLogger(__name__)

DEFAULT_LOOP = "react"
AUTO = "auto"  # the loop's name in a request that leaves it to the Router
USERS_CHOICE = "使用者指定"
SYSTEM_PROMPT = (
    "你是一個在使用者的程式碼與文件上工作的助理。需要資料時使用工具，"
    "工具回傳錯誤時依錯誤內容修正後再試。完成後直接回答使用者。")
_RECURSION_LIMIT = 100_000  # the run's own limits stop it long before this
TOO_LARGE_DETAIL = "state too large"
_UNDER_WAY = ("queued", "running", "pausing")  # statuses a run does not rest in
# What a run cannot be once the process that had it is gone (D16).
_INTERRUPTED = (*_UNDER_WAY, "awaiting_approval")
# While a run has one of these, what the user approved still counts.
_KEEPS_APPROVALS = ("queued", "running", "awaiting_approval")
# Events that announce what a commit would have made true: void if it is refused.
_ANNOUNCEMENTS = ("run.status", "run.result", "approval.requested")


def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": _RECURSION_LIMIT}


def _still_true(events: list[Event]) -> list[Event]:
    """The events of a refused commit that belong in the commit marking the failure."""
    return [ev for ev in events if ev["type"] not in _ANNOUNCEMENTS]


def _refusal(error: StateError) -> str:
    return TOO_LARGE_DETAIL if error.code == "TOO_LARGE" else f"state error: {error}"


def _error_detail(error: Exception) -> str:
    return f"{type(error).__name__}: {error}"[:500]


def _lost(message_kind: str) -> dict:
    """memory.error's data for a text of the user's that L3 would not keep (D15)."""
    return {"user_message_lost": True, "message_kind": message_kind}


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


class _MeteredLLM:
    """The LLM as a run sees it: every response's usage is counted."""

    def __init__(self, llm: LLMClient, count):
        self._llm = llm
        self._count = count

    async def complete(self, **kwargs) -> LLMResponse:
        response = await self._llm.complete(**kwargs)
        self._count(response["usage"])
        return response


class _Run:
    """A run L2 is working on, as it stands in memory."""

    def __init__(self, record: dict):
        self.record = record  # its fields, as last committed or kept
        self.run_id: str = record["run_id"]
        self.session_id: str = record["session_id"]
        self.root_id: str = self.run_id
        self.usage = Usage.from_dict(record.get("usage"))
        self.approvals = Approvals(record.get("approvals"))
        self.pending: list[Event] = []  # events of the step under way
        self.progress: dict | None = record.get("progress")
        self.kept = 0  # commits the committer still has to send
        self.unsaved: dict = {}  # the fields in them
        self.bare_failure = False  # its failure is being stored without the step's events
        self.task: asyncio.Task | None = None

    def count(self, usage: LLMUsage) -> None:
        self.usage.add(usage)

    @property
    def status(self) -> str:
        return self.record["status"]

    @property
    def limits(self) -> Limits:
        return Limits.of(LimitsConfig(), self.record.get("limits"))

    @property
    def loop(self) -> str:
        return self.record.get("loop") or DEFAULT_LOOP

    @property
    def to_route(self) -> bool:
        """Whether the Router is to choose the loop before the graph goes on."""
        return bool(self.record.get("route"))

    @property
    def thread_id(self) -> str:
        return self.record.get("thread_id") or f"{self.run_id}:0"

    @property
    def loop_history(self) -> list[dict]:
        """The loop of each thread the run has used, the present one last."""
        return (self.record.get("loop_history")
                or [{"loop": self.record.get("loop"), "thread_id": self.thread_id}])

    def first_loop(self, name: str, args: dict | None) -> dict:
        """The fields for the loop chosen for a run that had none yet."""
        return {"loop": name, "graph_args": args,
                "loop_history": [{"loop": name, "thread_id": self.thread_id}]}

    @property
    def edits(self) -> list[str]:
        """What the user has added to the prompt, in order."""
        return self.record.get("edits") or []

    @property
    def edits_applied(self) -> int:
        """How many of them are in the thread."""
        return self.record.get("edits_applied") or 0

    @property
    def summary(self) -> dict:
        return {"run_id": self.run_id, "status": self.status,
                "pause_reason": self.record["pause_reason"]}


class RunManager:
    def __init__(self, services):
        self._services = services
        self._store = services.store
        self._hub: EventHub = services.events
        self._config = services.config
        self.checkpointer = CommitCheckpointer(self._store)
        self.committer = StepCommitter(
            self._store, self._on_unavailable, self._on_recovered, on_refused=self._on_refused)
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_runs)
        self._runs: dict[str, _Run] = {}  # the runs not ended
        self._tasks: set[asyncio.Task] = set()  # what drives them, until it is done
        self._requests: set[asyncio.Task] = set()  # requests being served
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.recover_seconds = PROBE_SECONDS  # between tries, while the state store is down
        self._recovery: asyncio.Task | None = None

    def _lock(self, id: str) -> asyncio.Lock:
        """The lock of a session or a run; it lasts as long as someone holds or awaits it.
        A run's is taken before its session's."""
        return self._locks.setdefault(id, asyncio.Lock())

    # -- creating

    def _loop(self, name: str | None) -> LoopSpec:
        name = name or DEFAULT_LOOP
        spec = self._services.loops.get(name)
        if spec is None:
            raise ApiError(422, f"no such loop: {name}")
        return spec

    @staticmethod
    def _graph_args(spec: LoopSpec, given: dict | None) -> dict | None:
        if spec.args_model is None:
            if given:
                raise ApiError(422, f"{spec.name} takes no graph_args")
            return None
        try:
            return spec.args_model.model_validate(given or {}).model_dump(mode="json")
        except ValidationError as error:
            raise ApiError(422, json.loads(error.json(include_url=False))) from None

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
                if any(r.get("parent_run_id") is None for r in active):
                    raise ApiError(409, "the session has an active run")
                fields = {
                    "session_id": session_id, "status": "queued",
                    "loop": None if routed else spec.name, "route": routed,
                    "prompt": body.prompt, "graph_args": args,
                    "limits": Limits.of(self._config.limits, body.limits).to_dict(),
                    "usage": Usage().to_dict(),
                }
                run_id = await self._store.run_create(fields)
                run = _Run({**fields, "run_id": run_id, "parent_run_id": None,
                            "pause_reason": None})
                self._runs[run_id] = run
        except StateUnavailable as error:
            raise ApiError(503, error.message) from None
        async with self._lock(run_id):
            if run.status != "queued":  # found and stopped already
                return run.summary
            if not await self._services.sessions.save_instruction(
                    session_id, run_id, body.prompt, "prompt"):
                self._add(run, "memory.error", _lost("prompt"))
            try:
                chosen = [] if routed else [self._event(run, *self._selected(spec.name))]
                await self._set_status(run, "queued", then=chosen, fields={
                    "thread_id": run.thread_id, "loop_history": run.loop_history})
            except StateError as error:  # the run is there: it is paused if this stays so
                log.warning("run %s: its queued status is not stored yet: %s", run_id, error)
            except Exception as error:  # nothing will drive the run: it must not stay active
                await self._failed(run, _error_detail(error))
                raise
            self._start(run)
        return {"run_id": run_id, "status": "queued"}

    def _start(self, run: _Run, *, has_slot: bool = False) -> None:
        """Drive the run in a task of its own; has_slot if it holds one of the semaphore's."""
        run.task = asyncio.create_task(self._execute(run, has_slot))
        self._tasks.add(run.task)
        run.task.add_done_callback(self._tasks.discard)
        if has_slot:  # here, as a task cancelled before it starts runs nothing
            run.task.add_done_callback(lambda task: self._semaphore.release())

    @staticmethod
    def _selected(loop: str, reason: str = USERS_CHOICE) -> tuple[str, dict]:
        return "loop.selected", {"loop": loop, "reason": reason}

    # -- events and commits

    def _event(self, run: _Run, type: str, data: dict) -> Event:
        return Event(seq=None, run_id=run.run_id, type=type, ts=now(), data=data)

    def _add(self, run: _Run, type: str, data: dict) -> None:
        """An event for the step's commit."""
        run.pending.append(self._event(run, type, data))

    async def _emit(self, run: _Run, type: str, data: dict) -> None:
        """LoopDeps.emit: a fragment goes out now, anything else with its step."""
        ev = self._event(run, type, data)
        if TRANSIENT(ev):
            self._hub.publish(run.root_id, ev)
            return
        if type == "progress":
            ev["data"] = data = {**data, "current": data.get("current", run.usage.steps + 1)}
            run.progress = data
        run.pending.append(ev)

    async def _commit(
        self, run: _Run, fields: dict | None = None, cp: dict | None = None,
        events: list[Event] | None = None,
    ) -> None:
        """The fields and events in one commit, then the events published. Without events,
        those of the step."""
        of_step = events is None
        if of_step:
            events, run.pending = run.pending, []
        try:
            seqs = await self.committer.commit(run.root_id, run_fields=fields, events=events, cp=cp)
        except StateUnavailable:  # kept: _on_recovered or _on_refused hears of it
            run.kept += 1
            run.unsaved.update(fields or {})
            run.record.update(fields or {})
            raise
        except Exception:
            if of_step:
                run.pending = self._left_of(run, events) + run.pending
            raise
        if fields:
            run.record.update(fields)
        for ev, seq in zip(events, seqs):
            self._hub.publish(run.root_id, {**ev, "seq": seq})

    @staticmethod
    def _left_of(run: _Run, events: list[Event]) -> list[Event]:
        """_still_true, for a run whose commit is refused. The approvals it asked for in
        that commit are not asked for."""
        run.approvals.withdraw([ev["data"]["approval_id"] for ev in events
                                if ev["type"] == "approval.requested"])
        return _still_true(events)

    def _void(self, run: _Run) -> list[Event]:
        """Void the approvals not used: approval.resolved for each (D10)."""
        return [self._event(run, "approval.resolved", {
            "approval_id": approval_id, "run_id": run.run_id, "decision": "void",
            "by": "system"}) for approval_id in run.approvals.void()]

    async def _set_status(
        self, run: _Run, status: str, reason: str | None = None, *, cp: dict | None = None,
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
        try:
            await self._commit(run, fields, cp, events)
        except StateUnavailable:
            raise  # kept
        except Exception:
            if of_request:  # it has not happened
                run.approvals.restore(approvals)
            raise
        await self._services.sessions.publish(run.session_id)

    def _on_unavailable(self, root_run_id: str) -> None:
        log.warning("the state store is unavailable; new runs are refused until it is back")

    async def _on_recovered(self, root_run_id: str, events: list[Event], seqs: list[int]) -> None:
        for ev, seq in zip(events, seqs):
            self._hub.publish(root_run_id, {**ev, "seq": seq})
        run = self._runs.get(root_run_id)
        if run is None:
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
        await self._cancel(run)  # it only waited to go on
        async with self._lock(run.run_id):
            run.kept, run.unsaved = 0, {}
            if run.status != "failed":
                run.pending = self._left_of(run, events) + run.pending
                await self._failed(run, _refusal(error))
            elif run.bare_failure:
                log.error("run %s: its failure cannot be stored: %s", run.run_id, error)
                await self._ended(run)
            else:
                run.bare_failure, run.pending = True, []
                await self._failed(run, run.record["detail"])

    @staticmethod
    async def _cancel(run: _Run) -> None:
        if run.task is not None and not run.task.done():
            run.task.cancel()
            await asyncio.gather(run.task, return_exceptions=True)

    # -- running

    def _deps(self, run: _Run) -> LoopDeps:
        async def limits_check() -> str | None:
            return run_limits.check(run.usage, run.limits)

        async def emit(type: str, data: dict) -> None:
            await self._emit(run, type, data)

        return LoopDeps(
            llm=_MeteredLLM(self._services.llm, run.count), tools=self._services.tools,
            emit=emit, system=SYSTEM_PROMPT, limits_check=limits_check,
            approvals=run.approvals)

    def _graph(self, run: _Run, spec: LoopSpec | None = None, args: dict | None = None):
        """The run's graph; that of another loop, if spec is given."""
        if spec is None:
            spec, args = self._loop(run.loop), run.record.get("graph_args")
        deps = self._deps(run)
        if spec.args_model is None:
            graph = spec.builder(deps)
        else:
            graph = spec.builder(deps, spec.args_model.model_validate(args))
        return graph.compile(checkpointer=self.checkpointer)

    async def _add_input(self, graph, thread_id: str, values: dict, *, new: bool) -> dict:
        """Put values in the thread as its next input, to go on from the graph's start.
        Returns what a commit has to hold for it; the commit is the caller's."""
        given = [StateUpdate(values, START)]
        # Without the first of the two, what the last node has written would be lost.
        settled = [StateUpdate(None, END)]
        try:
            await graph.abulk_update_state(
                _config(thread_id), [given] if new else [settled, given])
        finally:
            added = self.checkpointer.take(thread_id)
        return added

    async def _add_edits(
        self, run: _Run, edits: list[str], unknown: list[str] | None = None,
        chosen: tuple[LoopSpec, dict | None] | None = None,
    ) -> dict:
        """The edits not in the run's thread yet go into it (_add_input). unknown are the
        calls that may have run before a crash, if not as in the record; chosen is the loop
        and its graph_args, if not the record's."""
        spec, args = chosen or (self._loop(run.loop), run.record.get("graph_args"))
        if unknown is None:
            unknown = run.record.get("perhaps_run") or []
        graph = self._graph(run, spec, args)
        state = (await graph.aget_state(_config(run.thread_id))).values
        history = state.get("messages")
        if history:
            values = spec.further(state, edits[run.edits_applied:], unknown)
        else:
            values = first_input(run.record["prompt"], *edits)
        return await self._add_input(graph, run.thread_id, values, new=not history)

    async def _execute(self, run: _Run, has_slot: bool) -> None:
        try:
            async with contextlib.nullcontext() if has_slot else self._semaphore:
                await self._drive(run)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("run %s ended unexpectedly", run.run_id)

    async def _drive(self, run: _Run) -> None:
        self._hub.reopen(run.root_id)
        run.usage.start()
        try:
            interrupts = graph = None
            while await self._goes_on(run, graph, interrupts):
                if run.to_route:
                    if not await self._route(run):
                        return
                    continue  # it may have been stopped or edited meanwhile
                graph = graph or self._graph(run)
                interrupts = await self._stream(run, graph)
        except asyncio.CancelledError:
            raise  # the process is ending: nothing more is committed
        except Exception as error:
            self.checkpointer.take(run.thread_id)
            async with self._lock(run.run_id):
                await self._broken_off(run, error)
        finally:
            run.usage.stop()

    async def _broken_off(self, run: _Run, error: Exception) -> None:
        """The step under way is lost; the thread is as the last commit left it."""
        if isinstance(error, StateUnavailable):
            await self._outage(run)
        elif isinstance(error, StateError):
            await self._failed(run, _refusal(error))
        elif isinstance(error, LLMError):
            detail = "refusal" if isinstance(error, LLMRefusal) else str(error)
            log.warning("run %s: the LLM failed: %s", run.run_id, detail)
            try:
                await self._pause(run, "llm_error", detail=detail)
            except StateUnavailable:
                pass  # kept, and the run rests
            except StateError as refused:
                await self._failed(run, _refusal(refused))
        else:
            log.error("run %s failed", run.run_id, exc_info=error)
            await self._failed(run, _error_detail(error))

    async def _goes_on(self, run: _Run, graph, interrupts: list[Any] | None) -> bool:
        """Settle where the run is, between two stretches of streaming: whether there is
        one more. interrupts are those the last one ended with, None before the first."""
        thread_id = run.thread_id
        async with self._lock(run.run_id):
            if run.status == "queued":
                await self._set_status(run, "running")
            elif run.status == "pausing" and run.record["pause_reason"] == "edit_pending":
                fields, cp = await self._edits_left(run)
                await self._set_status(run, "running", cp=cp, fields=fields)
            elif run.status == "pausing":
                await self._pause(run, "user_stop", cp=self.checkpointer.take(thread_id))
                return False
            elif interrupts:
                run.usage.stop()
                await self._interrupted(run, [i.value for i in interrupts],
                                        self.checkpointer.take(thread_id))
                return False
            elif interrupts is not None:
                run.usage.stop()
                # From the state: a thread that had finished already gives no chunks.
                final = (await graph.aget_state(_config(thread_id))).values.get("final")
                await self._completed(run, final, self.checkpointer.take(thread_id))
                return False
            else:  # edits kept while the loop was not chosen
                fields, cp = await self._edits_left(run)
                if fields:
                    await self._commit(run, fields, cp, [])
            return True

    async def _edits_left(self, run: _Run) -> tuple[dict, dict | None]:
        """Put the edits not applied yet in the thread: the fields that say so, and what to
        commit with them. Nothing, if there are none or the loop is still to be chosen."""
        if run.to_route or run.edits_applied == len(run.edits):
            return {}, None
        return {"edits_applied": len(run.edits)}, await self._add_edits(run, run.edits)

    async def _route(self, run: _Run) -> bool:
        """The Router chooses the run's loop (D5, D13), which is stored with loop.selected.
        False if the run rests instead, at a limit."""
        reason = run_limits.check(run.usage, run.limits)
        if reason is not None:
            async with self._lock(run.run_id):
                if run.status != "running":
                    return True  # stopped or edited: that is settled first
                await self._at_limit(run, reason, None)
                return False
        loops = [loop for loop in self._services.loops.describe() if loop["name"] in ROUTED]
        said = "\n\n".join([run.record["prompt"], *run.edits])
        choice = await route(_MeteredLLM(self._services.llm, run.count), said, loops,
                             current=run.record.get("loop"))
        async with self._lock(run.run_id):
            fields, cp = {}, None
            if run.record.get("loop") is None:
                fields = run.first_loop(choice["loop"], None)
            elif choice["loop"] != run.loop:
                fields, cp = await self._other_loop(run, self._loop(choice["loop"]), run.edits)
                fields["edits_applied"] = len(run.edits)
            fields |= {"route": False, "usage": run.usage.to_dict()}
            await self._commit(
                run, fields, cp, [self._event(run, *self._selected(**choice))])
        return True

    async def _stream(self, run: _Run, graph) -> list[Any]:
        """Run the graph on from the thread's checkpoint until it stops, or until the run is
        found pausing at the end of a step. Returns the interrupts it stopped at."""
        config = _config(run.thread_id)
        # A run that has not got through a step yet may have no checkpoint to go on from.
        begun = await self.checkpointer.aget_tuple(config) is not None
        graph_input = None if begun else first_input(run.record["prompt"])
        if (answer := run.approvals.answer()) is not None:
            graph_input = Command(resume=answer)
        interrupts: list[Any] = []
        # "custom" has to stay among the modes, used or not: with "updates" alone
        # LangGraph hands a chunk over before the node's writes have reached the
        # checkpointer, and the step's commit would lack them.
        async with contextlib.aclosing(graph.astream(
                graph_input, config, stream_mode=["updates", "custom"],
                durability="sync")) as stream:
            async for mode, chunk in stream:
                if mode == "custom":
                    await self._emit(run, chunk["type"], chunk["data"])
                elif "__interrupt__" in chunk:
                    interrupts.extend(chunk["__interrupt__"])
                elif not (chunk.get("__metadata__") or {}).get("cached"):
                    # A cached chunk repeats a step done before the run was resumed.
                    async with self._lock(run.run_id):
                        await self._step(run)
                        if run.status == "pausing":
                            break
        return interrupts

    async def _step(self, run: _Run) -> None:
        """A node has completed (D7)."""
        run.usage.steps += 1
        self._add(run, "usage.updated",
                  {"used": run.usage.to_dict(), "limits": run.limits.to_dict()})
        fields = {"usage": run.usage.to_dict(), "progress": run.progress,
                  **run.approvals.fields()}
        await self._commit(run, fields, self.checkpointer.take(run.thread_id))

    async def _pause(self, run: _Run, reason: str, *, cp: dict | None = None,
                     detail: str | None = None) -> None:
        run.usage.stop()
        await self._set_status(run, "paused", reason, cp=cp, detail=detail,
                               fields={"usage": run.usage.to_dict(), "detail": detail})

    async def _outage(self, run: _Run) -> None:
        """Pause a run the store went away from, unless what it last committed, kept or
        not, already is where it rests."""
        if run.status not in _UNDER_WAY:
            return
        try:
            await self._pause(run, "state_unavailable")
        except StateUnavailable:
            pass  # kept, behind the commit that failed
        except StateError as error:
            await self._failed(run, _refusal(error))

    async def _at_limit(self, run: _Run, reason: str, cp: dict | None) -> None:
        self._add(run, "limit.reached", {"kind": reason.removeprefix("limit_")})
        await self._pause(run, reason, cp=cp)

    async def _interrupted(self, run: _Run, values: list[Any], cp: dict) -> None:
        limit = next((v["limit"] for v in values if isinstance(v, dict) and "limit" in v), None)
        if limit is not None:
            await self._at_limit(run, limit, cp)
            return
        [ask] = values  # one node asks, for the whole turn
        run.pending += self._void(run)
        run.approvals.ask(ask)
        for request in ask["approvals"]:
            data = {key: request[key] for key in ("approval_id", "tool", "server", "args",
                                                  "preview") if key in request}
            self._add(run, "approval.requested", {**data, "run_id": run.run_id})
        await self._set_status(run, "awaiting_approval", cp=cp,
                               fields={"usage": run.usage.to_dict()})

    async def _completed(self, run: _Run, final: str | None, cp: dict) -> None:
        text = final or ""
        self._add(run, "run.result", {"text": text})
        await self._set_status(run, "completed", cp=cp,
                               fields={"result": text, "usage": run.usage.to_dict()})
        await self._ended(run)

    async def _failed(self, run: _Run, detail: str) -> None:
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

    async def _ended(self, run: _Run) -> None:
        """The run is over and stored as such. Does its work once."""
        if self._runs.pop(run.run_id, None) is None:
            return
        self._hub.finish(run.root_id)
        if run.status == "aborted":
            await self._delete_threads(run.record)
        if run.status == "completed" and run.record.get("parent_run_id") is None:
            self._services.sessions.start_auto_title(run.session_id, run.record["prompt"])

    async def _delete_threads(self, record: dict) -> None:
        """Those of an aborted run. What cannot be deleted now is left to recover()."""
        run, left = _Run(record), False
        for thread in run.loop_history:
            try:
                await self.checkpointer.adelete_thread(thread["thread_id"])
            except Exception as error:  # the run is over all the same
                log.warning("thread %s is not deleted: %s", thread["thread_id"], error)
                left = True
        if not left:
            try:
                await self.committer.commit(run.run_id, run_fields={"threads_left": False})
            except Exception as error:  # kept, or deleted again later: no harm
                log.warning("run %s: not stored that its threads are gone: %s",
                            run.run_id, error)

    # -- requests to a run

    @contextlib.asynccontextmanager
    async def _requested(self, run_id: str, *statuses: str) -> AsyncIterator[_Run]:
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
            if statuses and run.status not in statuses:
                raise ApiError(409, f"the run is {run.status}")
            yield run

    async def _load(self, run_id: str) -> _Run | None:
        """A run of an earlier process, under its lock. What it was doing then is over (D16)."""
        record = await self._store.run_get(run_id)
        if record is None:
            return None
        async with self._lock(record["session_id"]):  # it may just be being created
            if run_id in self._runs:
                return self._runs[run_id]
        run = _Run(record)
        if run.status in _INTERRUPTED:
            await self._restarted(run)
        elif run.status in ACTIVE_STATUSES:
            self._runs[run_id] = run
        return run

    async def _restarted(self, run: _Run) -> None:
        fields: dict = {}
        if run.status in ("running", "pausing"):
            fields["cut_off"] = True  # maybe in the middle of a tool
        if run.record.get("parent_run_id") is not None:
            # Its events belong in the root's log, whose own pause says what happened.
            run.approvals.void()
            fields = {**fields, **run.approvals.fields(),
                      "status": "paused", "pause_reason": "server_restart"}
            await self.committer.commit(run.run_id, run_fields=fields)
            run.record.update(fields)
            return
        self._runs[run.run_id] = run
        try:
            await self._set_status(run, "paused", "server_restart", fields=fields, events=[])
        except StateUnavailable:
            pass  # kept, and the run rests
        except Exception:
            del self._runs[run.run_id]
            raise

    async def _remember(self, run: _Run, text: str, message_kind: str) -> None:
        """Keep what the user said in L3's memory (D15), once the run has it."""
        if await self._services.sessions.save_instruction(
                run.session_id, run.run_id, text, message_kind):
            return
        try:
            await self._commit(run, events=[self._event(run, "memory.error", _lost(message_kind))])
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
            edits = run.edits if body.edit_prompt is None else [*run.edits, body.edit_prompt]
            events: list[Event] = []
            fields: dict = {"edits": edits, "route": routed}
            if not routed:  # else they are applied once the loop is chosen
                fields["edits_applied"] = len(edits)
            cp = None
            if run.record.get("cut_off"):
                values = (await self._graph(run).aget_state(_config(run.thread_id))).values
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

    async def _other_loop(
        self, run: _Run, spec: LoopSpec, edits: list[str]
    ) -> tuple[dict, dict]:
        """A new thread for another loop (D13): the run's fields, and what to commit."""
        args = self._graph_args(spec, None)
        state = await self._graph(run).aget_state(_config(run.thread_id))
        text = handover([run.record["prompt"], *edits], answer_so_far(state.values))
        thread_id = f"{run.run_id}:{len(run.loop_history)}"
        cp = await self._add_input(
            self._graph(run, spec, args), thread_id, first_input(text), new=True)
        history = [*run.loop_history, {"loop": spec.name, "thread_id": thread_id}]
        return {"loop": spec.name, "graph_args": args, "thread_id": thread_id,
                "loop_history": history}, cp

    async def _resumed(
        self, run: _Run, events: list[Event], fields: dict, cp: dict | None, *,
        void: bool = False,
    ) -> None:
        """Commit that a resting run runs again, or waits for a slot to, and start it."""
        has_slot = not self._semaphore.locked()
        if has_slot:
            await self._semaphore.acquire()  # at once
        started = False
        try:
            await self._set_status(run, "running" if has_slot else "queued", events=events,
                                   fields={"detail": None, **fields}, cp=cp, void=void)
            self._start(run, has_slot=has_slot)
            started = True
        except StateUnavailable:  # kept: it is paused behind that
            await self._outage(run)
        finally:
            if has_slot and not started:
                self._semaphore.release()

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
        """Pause the runs an earlier process left unfinished (D16). While the state store is
        down it is tried again in the background."""
        try:
            await self._recover_all()
        except StateUnavailable as error:
            log.warning("runs are recovered once the state store is there: %s", error)
            if self._recovery is None or self._recovery.done():
                self._recovery = asyncio.create_task(self._recover_later())

    async def _recover_later(self) -> None:
        while True:
            await asyncio.sleep(self.recover_seconds)
            try:
                return await self._recover_all()
            except StateUnavailable:
                pass
            except Exception:
                log.exception("while recovering runs; trying again")

    async def _recover_all(self) -> None:
        seen: set[str] = set()
        # Until a listing has nothing new: it may not hold every run at once.
        while found := [r["run_id"] for r in await self._store.run_list(None, list(_INTERRUPTED))
                        if r["run_id"] not in seen]:
            for run_id in found:
                seen.add(run_id)
                async with self._lock(run_id):
                    if run_id in self._runs:
                        continue  # this process has it
                    try:
                        await self._load(run_id)
                    except StateUnavailable:
                        raise
                    except Exception:
                        log.exception("run %s is not recovered", run_id)
        for record in await self._store.run_list(None, ["aborted"]):
            if record.get("threads_left"):
                await self._delete_threads(record)

    # -- reading

    async def get(self, run_id: str) -> dict:
        run = self._runs.get(run_id)
        try:
            record = await self._store.run_get(run_id)
            if record is None:
                raise ApiError(404, f"no run: {run_id}")
            children = [r for r in await self._store.run_list(record["session_id"])
                        if r.get("parent_run_id") == run_id]
        except StateUnavailable as error:
            if run is None:
                raise ApiError(503, error.message) from None
            return {"run": dict(run.record), "children": []}
        if run is not None and run.unsaved:
            record = {**record, **run.unsaved}
        return {"run": record, "children": children}

    # -- the end

    async def wait_idle(self) -> None:
        """Until no run's task is working (tests)."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            await asyncio.sleep(0)  # gather does not yield for tasks done already

    async def shutdown(self) -> None:
        """Stop every run where it is, committing nothing more: as the process ending."""
        tasks = [*self._tasks, *self._requests]
        if self._recovery is not None:
            tasks.append(self._recovery)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.committer.aclose()
