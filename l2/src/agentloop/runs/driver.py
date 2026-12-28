"""Driving a run: its task, the Router, the graph, and each step's commit (D5, D7, D11).

Each run's graph runs in a task of its own, at most max_concurrent_runs at once. Every node
that completes is a step: its events, the run's usage and what the checkpointer holds go into
one commit, and only then are the events published. Only a tool call is told of at once: a
commit of the events so far, with its tool.started, comes before it (_announce). The task holds the run's lock at the end
of each step and where the run settles. A request to a run at work only sets it to pausing;
the task acts on that when the step under way has ended.

A run whose loop the Router is to choose has `route` in its record until the commit that
stores the choice, with loop.selected. The Router is asked in the run's task, before the
graph goes on; until then what the user adds is kept in edits only, as the thread it belongs
in is not known.

A thread's system prompt, with what L3 remembers, and its tool definitions are made as the
thread begins, and stored in the run's record before the first request (_begin_thread). They
stay as they are for as long as the thread does: with others the API would refuse the thinking
blocks of the requests before, and the cached prefix would be lost. Another loop's thread gets
its own; sub-agents have their root's system prompt, and tool definitions of their own.
"""

import asyncio
import contextlib
import logging
from typing import Any

from langgraph.types import Command

from agentloop.llm.client import LLMError, LLMRefusal
from agentloop.loop.router import ROUTED, route
from agentloop.loop.state import first_input
from agentloop.loop.system_prompt import system_prompt
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import Event
from agentloop.runs import limits as run_limits
from agentloop.runs.commits import error_detail, refusal
from agentloop.runs.run import Run
from agentloop.runs.threads import MeteredLLM, RunThreads, StoredArgsError, thread_config

log = logging.getLogger(__name__)

MEMORY_TIMEOUT = 5.0  # a run waits no longer than this for what L3 remembers
USERS_CHOICE = "使用者指定"


class RunDriver(RunThreads):
    def __init__(self, services):
        super().__init__(services)
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_runs)
        self._tasks: set[asyncio.Task] = set()  # what drives the runs, until it is done

    def _start(self, run: Run, *, has_slot: bool = False) -> None:
        """Drive the run in a task of its own; has_slot if it holds one of the semaphore's."""
        run.task = asyncio.create_task(self._execute(run, has_slot))
        self._tasks.add(run.task)
        run.task.add_done_callback(self._tasks.discard)
        if has_slot:  # here, as a task cancelled before it starts runs nothing
            run.task.add_done_callback(lambda task: self._semaphore.release())

    async def _resumed(
        self, run: Run, events: list[Event], fields: dict, cp: dict | None, *,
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

    async def _execute(self, run: Run, has_slot: bool) -> None:
        try:
            async with contextlib.nullcontext() if has_slot else self._semaphore:
                await self._drive(run)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("run %s ended unexpectedly", run.run_id)

    async def _drive(self, run: Run) -> None:
        self._hub.reopen(run.root_id)
        run.usage.start()
        try:
            interrupts = graph = None
            while await self._goes_on(run, graph, interrupts):
                if run.to_route:
                    if not await self._route(run):
                        return
                    continue  # it may have been stopped or edited meanwhile
                if run.system_prompt is None or run.tools is None:
                    await self._begin_thread(run)
                    continue  # likewise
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

    async def _broken_off(self, run: Run, error: Exception) -> None:
        """The step under way is lost; the thread is as the last commit left it."""
        if isinstance(error, StateUnavailable):
            await self._outage(run)
        elif isinstance(error, StateError):
            await self._failed(run, refusal(error))
        elif isinstance(error, LLMError):
            detail = "refusal" if isinstance(error, LLMRefusal) else str(error)
            log.warning("run %s: the LLM failed: %s", run.run_id, detail)
            try:
                await self._pause(run, "llm_error", detail=detail)
            except StateUnavailable:
                pass  # kept, and the run rests
            except StateError as refused:
                await self._failed(run, refusal(refused))
        else:
            log.error("run %s failed", run.run_id, exc_info=error)
            await self._failed(run, error_detail(error))

    async def _goes_on(self, run: Run, graph, interrupts: list[Any] | None) -> bool:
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
                final = (await graph.aget_state(thread_config(thread_id))).values.get("final")
                await self._completed(run, final, self.checkpointer.take(thread_id))
                return False
            else:  # edits kept while the loop was not chosen
                fields, cp = await self._edits_left(run)
                if fields:
                    await self._commit(run, fields, cp, [])
            return True

    @staticmethod
    def _selected(loop: str, reason: str = USERS_CHOICE) -> tuple[str, dict]:
        return "loop.selected", {"loop": loop, "reason": reason}

    async def _route(self, run: Run) -> bool:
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
        choice = await route(MeteredLLM(self._services.llm, run.count), said, loops,
                             current=self._loop_to_keep(run))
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

    def _loop_to_keep(self, run: Run) -> str | None:
        """The loop the run stays in if the Router fails: its own, if that can go on."""
        if run.record.get("loop") is None:
            return None
        try:
            self._stored_args(run, self._loop(run.loop))
        except StoredArgsError:
            return None
        return run.loop

    async def _begin_thread(self, run: Run) -> None:
        """Make what the run's thread lacks of its system prompt and tool definitions, and
        store it."""
        async def prompt() -> dict:
            if run.system_prompt is not None:
                return {}
            memory = await self._remembered(run.session_id)
            text = system_prompt(memory, [run.record["prompt"], *run.edits])
            return {"system_prompt": {"thread_id": run.thread_id, "text": text}}

        async def tools() -> dict:
            if run.tools is not None:
                return {}
            await self._tools_relisted()
            return self._chosen_tools(run)

        made = await asyncio.gather(prompt(), tools())
        async with self._lock(run.run_id):
            await self._commit(run, made[0] | made[1], events=[])

    async def _remembered(self, session_id: str) -> dict | None:
        """L3's memory_context, or None: a run goes on without it."""
        try:
            async with asyncio.timeout(MEMORY_TIMEOUT):
                return await self._services.tools.call_raw(
                    "l3", "memory_context", {"session_id": session_id})
        except Exception as error:
            log.warning("session %s: no memory to be had: %r", session_id, error)
            return None

    async def _stream(self, run: Run, graph) -> list[Any]:
        """Run the graph on from the thread's checkpoint until it stops, or until the run is
        found pausing at the end of a step. Returns the interrupts it stopped at."""
        config = thread_config(run.thread_id)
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
                        if run.halting:
                            break
        return interrupts

    async def _step(self, run: Run) -> None:
        """A node has completed (D7)."""
        run.usage.steps += 1
        self._add(run, "usage.updated",
                  {"used": run.usage.to_dict(), "limits": run.limits.to_dict()})
        fields = {"usage": run.usage.to_dict(), "progress": run.progress,
                  **run.approvals.fields()}
        await self._commit(run, fields, self.checkpointer.take(run.thread_id))

    async def _interrupted(self, run: Run, values: list[Any], cp: dict) -> None:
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
