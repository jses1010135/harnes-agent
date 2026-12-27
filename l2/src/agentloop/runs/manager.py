"""The RunManager: creates runs, drives their graphs and commits each step (D6, D7, D15).

Each run's graph runs in a task of its own, at most max_concurrent_runs at once. Every
node that completes is a step: its events, the run's usage and what the checkpointer holds
go into one commit, and only then are the events published. An event is published only
with the seq its commit gave it, so a client never sees one the store does not have.
"""

import asyncio
import json
import logging
from typing import Any

from pydantic import ValidationError

from agentloop.events import EventHub
from agentloop.llm.client import LLMClient, LLMResponse, Usage as LLMUsage
from agentloop.loop.checkpointer import CommitCheckpointer
from agentloop.loop.deps import LoopDeps
from agentloop.loop.registry import LoopSpec
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import ACTIVE_STATUSES, TRANSIENT, ApiError, CreateRun, Event
from agentloop.runs import limits as run_limits
from agentloop.runs.committer import StepCommitter
from agentloop.runs.limits import Limits, Usage
from agentloop.sessions import now

log = logging.getLogger(__name__)

DEFAULT_LOOP = "react"
SYSTEM_PROMPT = (
    "你是一個在使用者的程式碼與文件上工作的助理。需要資料時使用工具，"
    "工具回傳錯誤時依錯誤內容修正後再試。完成後直接回答使用者。")
_RECURSION_LIMIT = 100_000  # the run's own limits stop it long before this
TOO_LARGE_DETAIL = "state too large"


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
        self.record = record  # its fields, as last committed
        self.run_id: str = record["run_id"]
        self.session_id: str = record["session_id"]
        self.root_id: str = self.run_id
        self.usage = Usage.from_dict(record.get("usage"))
        self.limits = Limits(**record["limits"])
        self.pending: list[Event] = []  # events of the step under way
        self.progress: dict | None = record.get("progress")
        self.unsaved: dict = {}  # fields the store could not be given yet
        self.task: asyncio.Task | None = None

    def count(self, usage: LLMUsage) -> None:
        self.usage.add(usage)


class RunManager:
    def __init__(self, services):
        self._services = services
        self._store = services.store
        self._hub: EventHub = services.events
        self._config = services.config
        self.checkpointer = CommitCheckpointer(self._store)
        self.committer = StepCommitter(self._store, self._on_unavailable, self._on_recovered)
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_runs)
        self._runs: dict[str, _Run] = {}  # the runs not ended
        self._tasks: set[asyncio.Task] = set()  # what drives them, until it is done
        self._locks: dict[str, asyncio.Lock] = {}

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

    async def create(self, session_id: str, body: CreateRun) -> dict:
        if self.committer.unavailable:
            raise ApiError(503, "the state store is unavailable")
        spec = self._loop(body.loop)
        args = self._graph_args(spec, body.graph_args)
        try:
            # Check and create under one lock: of two at once, only one is created.
            async with self._locks.setdefault(session_id, asyncio.Lock()):
                if await self._store.session_get(session_id) is None:
                    raise ApiError(404, f"no session: {session_id}")
                active = await self._store.run_list(session_id, sorted(ACTIVE_STATUSES))
                if any(r.get("parent_run_id") is None for r in active):
                    raise ApiError(409, "the session has an active run")
                fields = {
                    "session_id": session_id, "status": "queued", "loop": spec.name,
                    "prompt": body.prompt, "graph_args": args,
                    "limits": Limits.of(self._config.limits, body.limits).to_dict(),
                    "usage": Usage().to_dict(),
                }
                run_id = await self._store.run_create(fields)
        except StateUnavailable as error:
            raise ApiError(503, error.message) from None
        run = _Run({**fields, "run_id": run_id, "parent_run_id": None, "pause_reason": None})
        self._runs[run_id] = run
        if not await self._services.sessions.save_instruction(
                session_id, run_id, body.prompt, "prompt"):
            self._add(run, "memory.error", {"user_message_lost": True, "message_kind": "prompt"})
        try:
            await self._set_status(run, "queued")
        except StateError as error:  # the run is there: it is paused if this stays so
            log.warning("run %s: its queued status is not stored yet: %s", run_id, error)
        self._start(run, self._first_input(body.prompt))
        return {"run_id": run_id, "status": "queued"}

    def _start(self, run: _Run, graph_input: Any) -> None:
        run.task = asyncio.create_task(self._execute(run, graph_input))
        self._tasks.add(run.task)
        run.task.add_done_callback(self._tasks.discard)

    @staticmethod
    def _first_input(prompt: str) -> dict:
        return {"messages": [{"role": "user", "content": prompt}], "plan": None,
                "final": None, "decisions": {}, "round": 0}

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

    async def _commit(self, run: _Run, fields: dict | None = None, cp: dict | None = None) -> None:
        """The step's events and fields in one commit, then the events published."""
        events, run.pending = run.pending, []
        try:
            seqs = await self.committer.commit(run.root_id, run_fields=fields, events=events, cp=cp)
        except StateUnavailable:
            raise  # the committer keeps the commit and publishes it once sent
        except StateError:
            run.pending = events + run.pending  # for the commit that marks the failure
            raise
        if fields:
            run.record.update(fields)
        for ev, seq in zip(events, seqs):
            self._hub.publish(run.root_id, {**ev, "seq": seq})

    async def _set_status(
        self, run: _Run, status: str, reason: str | None = None, *, cp: dict | None = None,
        detail: str | None = None, fields: dict | None = None,
    ) -> None:
        data = {"status": status, "pause_reason": reason}
        if detail is not None:
            data["detail"] = detail
        self._add(run, "run.status", data)
        await self._commit(run, {"status": status, "pause_reason": reason, **(fields or {})}, cp)
        await self._services.sessions.publish(run.session_id)

    def _on_unavailable(self, root_run_id: str) -> None:
        log.warning("the state store is unavailable; new runs are refused until it is back")

    async def _on_recovered(self, root_run_id: str, events: list[Event], seqs: list[int]) -> None:
        for ev, seq in zip(events, seqs):
            self._hub.publish(root_run_id, {**ev, "seq": seq})
        for run in list(self._runs.values()):
            if run.root_id == root_run_id and run.unsaved:
                unsaved, run.unsaved = run.unsaved, {}
                await self._set_status(run, unsaved["status"], unsaved.get("pause_reason"))

    # -- running

    def _deps(self, run: _Run) -> LoopDeps:
        async def limits_check() -> str | None:
            return run_limits.check(run.usage, run.limits)

        async def emit(type: str, data: dict) -> None:
            await self._emit(run, type, data)

        return LoopDeps(
            llm=_MeteredLLM(self._services.llm, run.count), tools=self._services.tools,
            emit=emit, system=SYSTEM_PROMPT, limits_check=limits_check)

    def _graph(self, run: _Run, deps: LoopDeps):
        spec = self._loop(run.record["loop"])
        if spec.args_model is None:
            graph = spec.builder(deps)
        else:
            graph = spec.builder(deps, spec.args_model.model_validate(run.record["graph_args"]))
        return graph.compile(checkpointer=self.checkpointer)

    async def _execute(self, run: _Run, graph_input: Any) -> None:
        try:
            async with self._semaphore:
                await self._drive(run, graph_input)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("run %s ended unexpectedly", run.run_id)

    async def _drive(self, run: _Run, graph_input: Any) -> None:
        thread_id = run.record.get("thread_id") or f"{run.run_id}:0"
        self._hub.reopen(run.root_id)
        run.usage.start()
        try:
            await self._set_status(run, "running", fields={"thread_id": thread_id})
            graph = self._graph(run, self._deps(run))
            config = {"configurable": {"thread_id": thread_id},
                      "recursion_limit": _RECURSION_LIMIT}
            interrupts, final = [], None
            async for mode, chunk in graph.astream(
                    graph_input, config, stream_mode=["updates", "custom"], durability="sync"):
                if mode == "custom":
                    await self._emit(run, chunk["type"], chunk["data"])
                elif "__interrupt__" in chunk:
                    interrupts.extend(chunk["__interrupt__"])
                else:
                    for update in chunk.values():
                        if isinstance(update, dict) and update.get("final") is not None:
                            final = update["final"]
                    await self._step(run, thread_id)
            cp = self.checkpointer.take(thread_id)
            run.usage.stop()
            if interrupts:
                await self._interrupted(run, [i.value for i in interrupts], cp)
            else:
                await self._completed(run, final, cp)
        except asyncio.CancelledError:
            raise  # the process is ending: nothing more is committed
        except StateUnavailable:
            self.checkpointer.take(thread_id)
            self._unsaved(run, {"status": "paused", "pause_reason": "state_unavailable"})
        except StateError as error:
            self.checkpointer.take(thread_id)
            too_large = error.code == "TOO_LARGE"
            await self._failed(run, TOO_LARGE_DETAIL if too_large else f"state error: {error}")
        except Exception as error:
            log.exception("run %s failed", run.run_id)
            self.checkpointer.take(thread_id)
            await self._failed(run, f"{type(error).__name__}: {error}"[:500])
        finally:
            run.usage.stop()

    async def _step(self, run: _Run, thread_id: str) -> None:
        """A node has completed (D7)."""
        run.usage.steps += 1
        self._add(run, "usage.updated",
                  {"used": run.usage.to_dict(), "limits": run.limits.to_dict()})
        await self._commit(run, {"usage": run.usage.to_dict(), "progress": run.progress},
                           self.checkpointer.take(thread_id))

    def _unsaved(self, run: _Run, fields: dict) -> None:
        """A status the store is given once it is back; until then GET /runs shows it."""
        run.unsaved = fields
        run.record.update(fields)

    async def _interrupted(self, run: _Run, values: list[Any], cp: dict) -> None:
        limit = next((v["limit"] for v in values if isinstance(v, dict) and "limit" in v), None)
        if limit is not None:
            self._add(run, "limit.reached", {"kind": limit.removeprefix("limit_")})
            await self._set_status(run, "paused", limit, cp=cp,
                                   fields={"usage": run.usage.to_dict()})
            return
        for value in values:
            self._add(run, "approval.requested", {**value, "run_id": run.run_id})
        await self._set_status(run, "awaiting_approval", cp=cp,
                               fields={"pending_approvals": len(values),
                                       "usage": run.usage.to_dict()})

    async def _completed(self, run: _Run, final: str | None, cp: dict) -> None:
        text = final or ""
        self._add(run, "run.result", {"text": text})
        await self._set_status(run, "completed", cp=cp,
                               fields={"result": text, "usage": run.usage.to_dict()})
        self._ended(run)
        if await self._first_of_session(run):
            self._services.sessions.start_auto_title(run.session_id, run.record["prompt"])

    async def _failed(self, run: _Run, detail: str) -> None:
        try:
            await self._set_status(run, "failed", detail=detail,
                                   fields={"detail": detail, "usage": run.usage.to_dict()})
        except StateUnavailable:
            self._unsaved(run, {"status": "failed", "pause_reason": None})
            return
        except StateError as error:
            log.error("run %s: its failure is not stored: %s", run.run_id, error)
        self._ended(run)

    def _ended(self, run: _Run) -> None:
        self._runs.pop(run.run_id, None)
        self._hub.finish(run.root_id)

    async def _first_of_session(self, run: _Run) -> bool:
        try:
            runs = await self._store.run_list(run.session_id)
        except StateError:
            return False
        roots = [r for r in runs if r.get("parent_run_id") is None]
        return bool(roots) and roots[0]["run_id"] == run.run_id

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

    async def shutdown(self) -> None:
        """Stop every run where it is, committing nothing more: as the process ending."""
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.committer.aclose()
