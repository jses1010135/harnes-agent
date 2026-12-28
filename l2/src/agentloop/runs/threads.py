"""A run's loop, its graph, and what goes into the graph's threads (D13).

What the user adds to the prompt is kept in the record (edits) until the commit that holds the
checkpoint it has gone into (edits_applied), so no stop, outage or restart loses it or applies
it twice. While the Router has yet to choose the loop it is kept in edits only, as the thread
it belongs in is not known.
"""

import json

from langgraph.graph import END, START
from langgraph.types import StateUpdate
from pydantic import BaseModel, ValidationError

from agentloop.llm.client import LLMClient, LLMResponse
from agentloop.loop.deps import LoopDeps
from agentloop.loop.react import definitions
from agentloop.loop.registry import LoopSpec
from agentloop.loop.state import answer_so_far, first_input, handover
from agentloop.loop.system_prompt import SYSTEM_PROMPT
from agentloop.models import ApiError
from agentloop.runs import limits as run_limits
from agentloop.runs.commits import RunCommits
from agentloop.runs.run import DEFAULT_LOOP, Run

_RECURSION_LIMIT = 100_000  # the run's own limits stop it long before this


def thread_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": _RECURSION_LIMIT}


class StoredArgsError(Exception):
    """A run's graph_args, valid when it was created, are not any more."""

    def __init__(self, loop: str, error: ValidationError):
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or 'graph_args'}: {e['msg']}" for e in error.errors())
        super().__init__(f"the run's graph_args are no longer valid for {loop}: {problems}")


class MeteredLLM:
    """The LLM as a run sees it: every response's usage is counted."""

    def __init__(self, llm: LLMClient, count):
        self._llm = llm
        self._count = count

    async def complete(self, **kwargs) -> LLMResponse:
        response = await self._llm.complete(**kwargs)
        self._count(response["usage"])
        return response


class RunThreads(RunCommits):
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
            details = json.loads(error.json(include_url=False, include_input=False))  # no NaN
            raise ApiError(422, [{**detail, "loc": ["body", "graph_args", *detail["loc"]]}
                                 for detail in details]) from None

    @staticmethod
    def _stored_args(run: Run, spec: LoopSpec) -> BaseModel | None:
        """The graph_args in the record, for the run's own loop."""
        if spec.args_model is None:
            return None
        try:
            return spec.args_model.model_validate(run.record.get("graph_args") or {})
        except ValidationError as error:
            raise StoredArgsError(spec.name, error) from None

    def _deps(self, run: Run) -> LoopDeps:
        async def limits_check() -> str | None:
            return run_limits.check(run.usage, run.limits)

        async def emit(type: str, data: dict) -> None:
            await self._emit(run, type, data)

        async def announce(calls_made: bool) -> None:
            await self._announce(run, calls_made)

        return LoopDeps(
            llm=MeteredLLM(self._services.llm, run.count), tools=self._services.tools,
            # Without one the thread has yet to begin: the graph is only to take its input.
            emit=emit, system=run.system_prompt or SYSTEM_PROMPT, limits_check=limits_check,
            approvals=run.approvals, announce=announce, definitions=run.tools or [])

    async def _tools_relisted(self) -> None:
        """Before _chosen_tools. A server that is down gets one more chance, within the
        gateway's time for a listing: what is missing then stays missing for the thread."""
        self._services.tools.retry_now()
        await self._services.tools.refresh()

    def _chosen_tools(self, run: Run) -> dict:
        """The tool definitions for the run's thread, as the field to store before its first
        request."""
        return run.tools_field(definitions(self._deps(run)))

    def _graph(self, run: Run, spec: LoopSpec | None = None, args: dict | None = None):
        """The run's graph; that of another loop, if spec is given."""
        if spec is None:
            spec = self._loop(run.loop)
            checked = self._stored_args(run, spec)
        else:
            checked = None if spec.args_model is None else spec.args_model.model_validate(args)
        return self._compiled(run, spec, checked)

    def _compiled(self, run: Run, spec: LoopSpec, args: BaseModel | None):
        deps = self._deps(run)
        graph = spec.builder(deps) if args is None else spec.builder(deps, args)
        return graph.compile(checkpointer=self.checkpointer)

    async def _thread_values(self, run: Run) -> dict:
        """The state of the run's thread. For that its graph need not be able to run, so
        stored graph_args that no longer hold do not matter."""
        spec = self._loop(run.loop)
        try:
            args = self._stored_args(run, spec)
        except StoredArgsError:
            args = spec.args_model.model_construct()
        graph = self._compiled(run, spec, args)
        return (await graph.aget_state(thread_config(run.thread_id))).values

    # -- input

    async def _add_input(self, graph, thread_id: str, values: dict, *, new: bool) -> dict:
        """Put values in the thread as its next input, to go on from the graph's start.
        Returns what a commit has to hold for it; the commit is the caller's."""
        given = [StateUpdate(values, START)]
        # Without the first of the two, what the last node has written would be lost.
        settled = [StateUpdate(None, END)]
        try:
            await graph.abulk_update_state(
                thread_config(thread_id), [given] if new else [settled, given])
        finally:
            added = self.checkpointer.take(thread_id)
        return added

    async def _add_edits(
        self, run: Run, edits: list[str], unknown: list[str] | None = None,
        chosen: tuple[LoopSpec, dict | None] | None = None,
    ) -> dict:
        """The edits not in the run's thread yet go into it (_add_input). unknown are the
        calls that may have run before a crash, if not as in the record; chosen is the loop
        and its graph_args, if not the record's."""
        spec, args = chosen or (self._loop(run.loop), run.record.get("graph_args"))
        if unknown is None:
            unknown = run.record.get("perhaps_run") or []
        graph = self._graph(run, spec, args)
        state = (await graph.aget_state(thread_config(run.thread_id))).values
        history = state.get("messages")
        if history:
            values = spec.further(state, edits[run.edits_applied:], unknown)
        else:
            values = first_input(run.record["prompt"], *edits)
        return await self._add_input(graph, run.thread_id, values, new=not history)

    async def _edits_left(self, run: Run) -> tuple[dict, dict | None]:
        """Put the edits not applied yet in the thread: the fields that say so, and what to
        commit with them. Nothing, if there are none or the loop is still to be chosen."""
        if run.to_route or run.edits_applied == len(run.edits):
            return {}, None
        return {"edits_applied": len(run.edits)}, await self._add_edits(run, run.edits)

    async def _other_loop(
        self, run: Run, spec: LoopSpec, edits: list[str]
    ) -> tuple[dict, dict]:
        """A new thread for another loop (D13): the run's fields, and what to commit."""
        args = self._graph_args(spec, None)
        values = await self._thread_values(run)
        text = handover([run.record["prompt"], *edits], answer_so_far(values))
        thread_id = f"{run.run_id}:{len(run.loop_history)}"
        cp = await self._add_input(
            self._graph(run, spec, args), thread_id, first_input(text), new=True)
        history = [*run.loop_history, {"loop": spec.name, "thread_id": thread_id}]
        return {"loop": spec.name, "graph_args": args, "thread_id": thread_id,
                "loop_history": history}, cp
