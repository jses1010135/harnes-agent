"""Child runs: the sub-agents a root run starts with spawn_subagent (D9, loop/subagent.py).

A child is a run with a record and a thread of its own, but no task of the RunManager's: it
is run inside its root's tools node, in the root's slot, and the root waits for it. It ends
with an answer (completed, at a limit too), with an error (failed), or because its root goes
no further (aborted); it never rests. The root is told in the tool's result, and goes on.

So a child is active only while its root's task is at work. An outage ends it, by commits kept
in front of the root's pause; a cancelled task leaves it to _end_children, or, if the process
is ending, to recover().
"""

import contextlib
import functools
import logging

from agentloop.llm.client import LLMRefusal
from agentloop.loop.deps import LoopDeps
from agentloop.loop.state import answer_so_far
from agentloop.loop.subagent import CHILD_LOOPS, STOPPED, SubagentError
from agentloop.mcp.state_store import StateError, StateUnavailable
from agentloop.models import ACTIVE_STATUSES, Event
from agentloop.runs import limits as run_limits
from agentloop.runs.commits import error_detail, refusal
from agentloop.runs.driver import RunDriver
from agentloop.runs.limits import Usage
from agentloop.runs.run import Run
from agentloop.runs.threads import thread_config

log = logging.getLogger(__name__)

_SUMMARY = 2_000  # characters of the answer in subagent.finished
_AT_LIMIT = {"limit_steps": "已達步數上限", "limit_tokens": "已達 token 上限",
             "limit_time": "已達時間上限"}


def _with_answer(text: str, answer: str) -> str:
    return f"{text}\n\n{answer}" if answer else text


def _failure(detail: str) -> str:
    return f"子 agent 失敗：{detail}"


def _detail(error: Exception) -> str:
    if isinstance(error, StateError):
        return refusal(error)
    return "refusal" if isinstance(error, LLMRefusal) else error_detail(error)


class RunChildren(RunDriver):
    def _deps(self, run: Run) -> LoopDeps:
        deps = super()._deps(run)
        if run.parent is None:
            deps.spawn = functools.partial(self.run_child, run.run_id)
            return deps

        async def limits_check() -> str | None:
            """Its own steps, and what its root has left of the rest."""
            if run.usage.steps >= run.limits.steps:
                return "limit_steps"
            return run_limits.check_shared(run.parent.usage, run.parent.limits)

        deps.limits_check, deps.for_subagent = limits_check, True
        return deps

    # -- running one

    async def run_child(self, parent_run_id: str, task: str, loop: str = "react") -> str:
        """Run a sub-agent to its end, within the tools node of the parent: its answer.
        SubagentError if there is none, StateUnavailable if the parent has to pause."""
        parent = self._runs.get(parent_run_id)
        if parent is None or parent.parent is not None:
            raise SubagentError("只有執行中的主 run 可以建立子 agent")
        if not task.strip() or loop not in CHILD_LOOPS:
            raise SubagentError("task 不可空白，loop 只能是 " + " 或 ".join(CHILD_LOOPS),
                                "INVALID_ARGUMENT")
        if parent.status != "running":
            raise SubagentError(STOPPED, "SUBAGENT_STOPPED")
        # The child's graph runs inside a node of the root's: LangGraph (1.3.6) takes it for one
        # of its own, not for a subgraph, because thread_config names another thread.
        return await self._run_child(parent, task, loop)

    async def _run_child(self, parent: Run, task: str, loop: str) -> str:
        run = await self._new_child(parent, task, loop)
        outage = None
        try:
            # The root's events so far, the call of the tool among them, come first.
            run.pending, parent.pending = [*parent.pending, self._event(
                parent, "subagent.spawned",
                {"run_id": run.run_id, "task": task, "loop": loop})], []
            async with self._lock(run.run_id):
                await self._set_status(run, "running", fields={
                    "thread_id": run.thread_id, "loop_history": run.loop_history})
            run.usage.start()
            status, text = await self._outcome(run)
            detail = None
        except StateUnavailable as error:
            outage, status, text, detail = error, "aborted", STOPPED, None
        except Exception as error:
            log.warning("child run %s failed: %r", run.run_id, error)
            status, detail = "failed", _detail(error)
            text = _failure(detail)
        async with self._lock(run.run_id):
            text = await self._end_child(run, status, text, detail)
        if outage is not None:
            raise outage
        if run.status != "completed":
            raise SubagentError(
                text, "SUBAGENT_STOPPED" if run.status == "aborted" else "SUBAGENT_FAILED")
        return text

    async def _new_child(self, parent: Run, task: str, loop: str) -> Run:
        fields = {
            "session_id": parent.session_id, "parent_run_id": parent.run_id,
            # Over until its first commit: so none whose creation is cut off is left active.
            "status": "aborted",
            "loop": loop, "prompt": task, "graph_args": None,
            "limits": {**parent.limits.to_dict(), "steps": self._config.subagents.max_steps},
            "usage": Usage().to_dict(),
        }
        try:
            run_id = await self._store.run_create(fields)
        except StateUnavailable:
            raise
        except Exception as error:
            raise SubagentError(_failure(_detail(error))) from error
        run = Run({**fields, "run_id": run_id, "pause_reason": None, "status": "queued"}, parent)
        self._runs[run_id] = run
        self._hub.child_started(run_id)
        return run

    async def _outcome(self, run: Run) -> tuple[str, str]:
        """Run the child's graph: the status it ends with, and what the root is told."""
        graph = self._graph(run)
        interrupts = [] if run.halting else await self._stream(run, graph)
        values = (await graph.aget_state(thread_config(run.thread_id))).values
        if run.halting:
            return "aborted", _with_answer(STOPPED, answer_so_far(values))
        if interrupts:
            # Nothing but a limit: a child is not to ask for an approval, and has no approve
            # node to go to. Anything else is a KeyError, and the child has failed.
            [reason] = [i.value["limit"] for i in interrupts]
            self._add(run, "limit.reached", {"kind": reason.removeprefix("limit_")})
            return "completed", _with_answer(_AT_LIMIT[reason], answer_so_far(values))
        return "completed", values.get("final") or ""

    # -- its end

    async def _end_child(
        self, run: Run, status: str, text: str, detail: str | None = None
    ) -> str:
        """Store that the child is over, under its lock, unless it is; its run.status is its
        last event, and subagent.finished follows it. A refused end is a failure, tried again
        with the root's events only, and then with none. Returns what the root is told."""
        run.usage.stop()
        cp = self.checkpointer.take(run.thread_id)
        if run.status not in ACTIVE_STATUSES:  # its kept commits were refused meanwhile
            return _failure(run.record.get("detail") or run.status)
        tries: list[list[Event] | None] = [
            None, [ev for ev in run.pending if ev["run_id"] == run.root_id], []]
        for pending in tries:
            if pending is not None:
                run.pending, cp = pending, None
            finished = self._event(run.parent, "subagent.finished",
                                   {"run_id": run.run_id, "summary": text[:_SUMMARY]})
            fields = {"detail": detail, "usage": run.usage.to_dict(),
                      "result": text if status == "completed" else None}
            try:
                await self._set_status(
                    run, status, detail=detail, cp=cp, fields=fields, then=[finished])
                break
            except StateUnavailable:  # kept
                if run.kept == 0:  # only its events are
                    await self._ended(run)
                raise
            except Exception as error:
                log.error("child run %s: its end is refused: %s", run.run_id, error)
                if status != "aborted":
                    status, detail = "failed", _detail(error)
                    text = _failure(detail)
        await self._ended(run)
        return text

    async def _end_children(self, run: Run) -> None:
        for child in [r for r in self._runs.values() if r.parent is run]:
            async with self._lock(child.run_id):
                if child.status in ACTIVE_STATUSES:
                    with contextlib.suppress(StateUnavailable):  # kept
                        await self._end_child(child, "aborted", STOPPED)

    async def _on_refused(self, run_id: str, events: list[Event], error: StateError) -> None:
        run = self._runs.get(run_id)
        if run is None or run.parent is None:
            await super()._on_refused(run_id, events, error)
            return
        # Not cancelled: its task is just ending it, as the commit was kept.
        async with self._lock(run_id):
            run.kept, run.unsaved = 0, {}
            with contextlib.suppress(StateUnavailable):  # kept
                if run.status in ACTIVE_STATUSES:
                    detail = refusal(error)
                    await self._end_child(run, "failed", _failure(detail), detail)
                elif not run.bare_failure:
                    # Its end was refused with the rest; the root's log has it as it was.
                    run.bare_failure = True
                    await self._send(run, {key: run.record.get(key) for key in (
                        "status", "pause_reason", "detail", "usage")}, None)
                else:
                    log.error("child run %s: its end cannot be stored: %s", run_id, error)
                await self._ended(run)
