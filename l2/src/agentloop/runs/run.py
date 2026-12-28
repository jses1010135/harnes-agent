"""A run as it stands in memory, read from its record."""

import asyncio
import json

from agentloop.config import LimitsConfig
from agentloop.llm.client import Usage as LLMUsage
from agentloop.models import Event
from agentloop.loop.approvals import Approvals
from agentloop.runs.limits import Limits, Usage

DEFAULT_LOOP = "react"


class Run:
    """A run L2 is working on, as it stands in memory."""

    def __init__(self, record: dict, parent: "Run | None" = None):
        """parent: the run whose tools node this one, a child, is run in."""
        self.record = record  # its fields, as last committed or kept
        self.run_id: str = record["run_id"]
        self.session_id: str = record["session_id"]
        self.parent = parent
        self.root_id: str = self.run_id if parent is None else parent.run_id
        self.usage = Usage.from_dict(record.get("usage"))
        self.approvals = Approvals(record.get("approvals"))
        self.pending: list[Event] = []  # events of the step under way
        self.progress: dict | None = record.get("progress")
        self.children: list[Run] = []  # those started by this process, ended or not
        # Those of an earlier process; None while it is not known which there are.
        self.left_over: list[Run] | None = []
        self.children_settled = True  # whether these are (runs/children.py)
        # By an outage in a child or between two calls: some may have run.
        self.tools_broken_off = False
        self.kept = 0  # commits the committer still has to send
        self.unsaved: dict = {}  # the fields in them
        self.bare_failure = False  # its failure is being stored without the step's events
        self.task: asyncio.Task | None = None

    def count(self, usage: LLMUsage) -> None:
        self.usage.add(usage)
        if self.parent is not None:
            self.parent.count(usage)

    @property
    def status(self) -> str:
        return self.record["status"]

    @property
    def halting(self) -> bool:
        """Whether it is to go no further than the step under way."""
        return (self.parent or self).status == "pausing"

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
    def system_prompt(self) -> str | None:
        """That of its present thread, once it has begun. A child has its root's."""
        if self.parent is not None:
            return self.parent.system_prompt
        stored = self.record.get("system_prompt") or {}
        return stored.get("text") if stored.get("thread_id") == self.thread_id else None

    @property
    def tools(self) -> list[dict] | None:
        """The tool definitions of its present thread, once they are chosen."""
        stored = self.record.get("tools") or {}
        return json.loads(stored["json"]) if stored.get("thread_id") == self.thread_id else None

    def tools_field(self, definitions: list[dict]) -> dict:
        """The field for them. As text: a store may change the order of an object's keys."""
        return {"tools": {"thread_id": self.thread_id, "json": json.dumps(definitions)}}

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
