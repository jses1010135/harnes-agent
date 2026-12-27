"""LangGraph's checkpointer over the StateStore, written out with each step's commit (D7).

aput and aput_writes write nothing: they keep what LangGraph saves in the thread's pending
commit, and the RunManager takes() it into the step's one state_commit. Reads see the
pending commit first, then what the store has.

Only the root namespace is kept: a subgraph that checkpoints on its own (checkpoint_ns
other than "") is refused, as one commit holds one checkpoint.
"""

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
    get_serializable_checkpoint_metadata,
    writes_sort_key,
)

from agentloop.mcp.state_store import StateStore


@dataclass
class PendingCommit:
    checkpoint: dict | None = None  # the latest checkpoint row not yet committed
    # Write rows by (checkpoint_id, task_id, idx), in the order they came.
    writes: dict[tuple[str, str, int], dict] = field(default_factory=dict)


def _thread(config: RunnableConfig) -> tuple[str, str]:
    configurable = config["configurable"]
    namespace = configurable.get("checkpoint_ns", "")
    if namespace:
        raise NotImplementedError(f"checkpoints of a subgraph are not kept: {namespace!r}")
    return configurable["thread_id"], namespace


def _json(value: Any) -> Any:
    """Metadata as the store keeps it: JSON."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _config(thread_id: str, namespace: str, checkpoint_id: str) -> RunnableConfig:
    return {"configurable": {
        "thread_id": thread_id, "checkpoint_ns": namespace, "checkpoint_id": checkpoint_id}}


def _merge_writes(stored: Sequence[dict], pending: Sequence[dict]) -> list[dict]:
    """As the store would have them: a regular write is kept once, the first; a special
    one (negative idx) is replaced."""
    merged = {(w["task_id"], w["idx"]): w for w in stored}
    for write in pending:
        key = (write["task_id"], write["idx"])
        if write["idx"] < 0 or key not in merged:
            merged[key] = write
    return sorted(merged.values(),
                  key=lambda w: writes_sort_key(w.get("task_path", ""), w["task_id"], w["idx"]))


class CommitCheckpointer(BaseCheckpointSaver):
    def __init__(self, store: StateStore, *, serde=None, retrying=lambda call: call()):
        """retrying: makes a read of the store, again if need be (StepCommitter.retrying)."""
        super().__init__(serde=serde)
        self._store = store
        self._retrying = retrying
        self._pending: dict[str, PendingCommit] = {}

    def take(self, thread_id: str) -> dict:
        """What the thread's next commit holds, {checkpoint, writes}; nothing is kept."""
        pending = self._pending.pop(thread_id, None) or PendingCommit()
        return {"checkpoint": pending.checkpoint, "writes": list(pending.writes.values())}

    # -- writing: into the pending commit

    async def aput(
        self, config: RunnableConfig, checkpoint: Checkpoint, metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id, namespace = _thread(config)
        kind, blob = self.serde.dumps_typed(checkpoint)
        row = {
            "thread_id": thread_id,
            "checkpoint_ns": namespace,
            "checkpoint_id": checkpoint["id"],
            "parent_checkpoint_id": config["configurable"].get("checkpoint_id"),
            "type": kind,
            "checkpoint": blob,
            "metadata": _json(get_serializable_checkpoint_metadata(config, metadata)),
        }
        pending = self._pending.setdefault(thread_id, PendingCommit())
        pending.checkpoint = row
        # Writes to an earlier checkpoint are in this one now.
        pending.writes = {
            key: w for key, w in pending.writes.items() if key[0] == row["checkpoint_id"]}
        return _config(thread_id, namespace, checkpoint["id"])

    async def aput_writes(
        self, config: RunnableConfig, writes: Sequence[tuple[str, Any]], task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id, namespace = _thread(config)
        checkpoint_id = config["configurable"]["checkpoint_id"]
        pending = self._pending.setdefault(thread_id, PendingCommit()).writes
        for position, (channel, value) in enumerate(writes):
            idx = WRITES_IDX_MAP.get(channel, position)
            key = (checkpoint_id, task_id, idx)
            if idx >= 0 and key in pending:
                continue
            kind, blob = self.serde.dumps_typed(value)
            pending.pop(key, None)  # a replaced special write goes last, as it came
            pending[key] = {
                "thread_id": thread_id, "checkpoint_ns": namespace,
                "checkpoint_id": checkpoint_id, "task_id": task_id, "task_path": task_path,
                "idx": idx, "channel": channel, "type": kind, "value": blob,
            }

    async def adelete_thread(self, thread_id: str) -> None:
        self._pending.pop(thread_id, None)
        await self._store.thread_delete(thread_id)

    # -- reading: the pending commit, then the store

    def _pending_writes(self, thread_id: str, checkpoint_id: str) -> list[dict]:
        pending = self._pending.get(thread_id)
        if pending is None:
            return []
        return [w for key, w in pending.writes.items() if key[0] == checkpoint_id]

    def _tuple(self, row: dict, writes: list[dict]) -> CheckpointTuple:
        thread_id, namespace = row["thread_id"], row["checkpoint_ns"]
        parent = row.get("parent_checkpoint_id")
        return CheckpointTuple(
            config=_config(thread_id, namespace, row["checkpoint_id"]),
            checkpoint=self.serde.loads_typed((row["type"], row["checkpoint"])),
            metadata=row["metadata"],
            parent_config=_config(thread_id, namespace, parent) if parent else None,
            pending_writes=[
                (w["task_id"], w["channel"], self.serde.loads_typed((w["type"], w["value"])))
                for w in writes],
        )

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        thread_id, namespace = _thread(config)
        wanted = get_checkpoint_id(config)
        pending = self._pending.get(thread_id)
        row = pending.checkpoint if pending is not None else None
        if row is not None and wanted in (None, row["checkpoint_id"]):
            stored_writes: list[dict] = []
        else:
            row = await self._retrying(
                lambda: self._store.checkpoint_get(thread_id, namespace, wanted))
            if row is None:
                return None
            stored_writes = row["pending_writes"]
        writes = _merge_writes(stored_writes, self._pending_writes(thread_id, row["checkpoint_id"]))
        return self._tuple(row, writes)

    async def alist(
        self, config: RunnableConfig | None, *, filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None, limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        """Newest first. Only one thread at a time: config names it."""
        if config is None:
            raise NotImplementedError("checkpoints are listed one thread at a time")
        thread_id, namespace = _thread(config)
        before_id = get_checkpoint_id(before) if before is not None else None
        wanted = get_checkpoint_id(config)

        def keep(row: dict) -> bool:
            return ((wanted is None or row["checkpoint_id"] == wanted)
                    and (before_id is None or row["checkpoint_id"] < before_id)
                    and all(row["metadata"].get(k) == v for k, v in (filter or {}).items()))

        rows: list[dict] = []
        pending = self._pending.get(thread_id)
        if pending is not None and pending.checkpoint is not None and keep(pending.checkpoint):
            rows.append(pending.checkpoint)
        # The store's limit cannot be used with a filter it does not apply.
        stored = await self._retrying(lambda: self._store.checkpoint_list(
            thread_id, namespace, before_id, None if filter or wanted else limit))
        rows += [row for row in stored if keep(row)
                 and all(row["checkpoint_id"] != r["checkpoint_id"] for r in rows)]
        for row in rows[:limit]:
            found = await self.aget_tuple(_config(thread_id, namespace, row["checkpoint_id"]))
            if found is not None:  # deleted meanwhile
                yield found
