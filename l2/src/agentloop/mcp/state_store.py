"""Where L2 keeps sessions, runs, events, checkpoints and memory: L3's state tools.

InMemoryStateStore keeps them in this process with the semantics of L3 over L4;
L3StateStore calls L3's /state-mcp. Records are plain dicts shaped as L4 returns them, and
checkpoint and write payloads are bytes on both.
"""

import asyncio
import base64
import contextlib
import json
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Protocol

from fastmcp import Client
from mcp import MCPError
from mcp_types import (
    CONNECTION_CLOSED,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    REQUEST_TIMEOUT,
)


class StateError(Exception):
    """A state call that failed; the subclasses are the failures callers treat apart."""

    def __init__(self, code: str, message: str, hint: str = ""):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.hint = hint


class StateNotFound(StateError):
    def __init__(self, message: str, hint: str = "", code: str = "NOT_FOUND"):
        super().__init__(code, message, hint)


class StateUnavailable(StateError):
    """L3 or L4 cannot be reached or did not answer in time; trying again may help."""

    def __init__(self, message: str, hint: str = "", code: str = "UNAVAILABLE"):
        super().__init__(code, message, hint)


class StateStore(Protocol):
    async def session_create(self, meta: dict) -> str: ...
    async def session_get(self, id: str) -> dict | None: ...
    async def session_list(self) -> list[dict]: ...
    async def session_update(self, id: str, meta: dict) -> None: ...
    async def run_create(self, run: dict) -> str: ...
    async def run_get(self, id: str) -> dict | None: ...
    async def run_list(
        self, session_id: str | None = None, status: str | list[str] | None = None
    ) -> list[dict]: ...
    async def commit(
        self, commit_id: str, run_id: str, *, run_fields: dict | None = None,
        events: Sequence[dict] = (), checkpoint: dict | None = None,
        writes: Sequence[dict] = (),
    ) -> list[int]: ...
    async def events_read(self, run_id: str, after_seq: int, limit: int = 500) -> list[dict]: ...
    async def checkpoint_get(
        self, thread_id: str, ns: str = "", checkpoint_id: str | None = None
    ) -> dict | None: ...
    async def checkpoint_list(
        self, thread_id: str, ns: str | None = None, before: str | None = None,
        limit: int | None = None,
    ) -> list[dict]: ...
    async def thread_delete(self, thread_id: str) -> int: ...
    async def memory_write(
        self, scope: str, content: str, kind: str = "event", metadata: dict | None = None
    ) -> dict: ...
    async def memory_list(
        self, scope: str, kind: str | None = None, metadata_filter: dict | None = None,
        after_id: int | None = None, limit: int = 100,
    ) -> list[dict]: ...
    async def available(self) -> bool: ...
    async def aclose(self) -> None: ...


def _invalid(message: str) -> StateError:
    return StateError("INVALID_ARGUMENT", message)


def _wire_json(value: Any) -> str:
    """The JSON that would be sent; INVALID_ARGUMENT for a value that has none."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        text.encode("utf-8")  # a lone surrogate has no UTF-8 form
    except (TypeError, ValueError, RecursionError) as error:
        raise _invalid(f"not JSON serialisable: {error}") from None
    return text


def _copy(value: Any) -> Any:
    """What L4 would give back, sharing nothing with the caller."""
    return json.loads(_wire_json(value))


def _check_tags(value: Any) -> None:
    """L3 refuses the wire forms of bytes and vectors anywhere: L4 would not read them back."""
    if isinstance(value, dict):
        if len(value) == 1 and any(
                key in ("$b64", "$f32") and isinstance(part, str) for key, part in value.items()):
            raise _invalid("an object whose only key is $b64 or $f32 cannot be stored")
        value = list(value.values())
    if isinstance(value, list):
        for part in value:
            _check_tags(part)


def _accept(value: Any) -> Any:
    """A copy of a value the caller wants stored; INVALID_ARGUMENT if L3 would refuse it."""
    value = _copy(value)
    try:
        _check_tags(value)
    except RecursionError:
        raise _invalid("not JSON serialisable: nested too deeply") from None
    return value


def _payload(record: dict, key: str) -> bytes:
    value = record.get(key)
    if not isinstance(value, (bytes, bytearray)):
        raise _invalid(f"{key} must be bytes")
    return bytes(value)


# -- in memory -------------------------------------------------------------------------

_RUN_COLUMNS = ("session_id", "parent_run_id", "status", "pause_reason", "loop",
                "pending_approvals")
_REQUIRED_RUN = ("session_id", "status")
_RESERVED_RUN = ("run_id", "created_at", "updated_at")
_EVENT_KEYS = {"type", "ts", "data"}
_CHECKPOINT_KEYS = ("thread_id", "checkpoint_ns", "checkpoint_id", "parent_checkpoint_id",
                    "type", "checkpoint", "metadata")
_WRITE_KEYS = {"thread_id", "checkpoint_ns", "checkpoint_id", "task_id", "task_path", "idx",
               "channel", "type", "value"}
_MEMORY_KINDS = ("event", "fact", "message", "decision", "tool_result")
_FILTER_KEY = re.compile(r"[A-Za-z0-9_]+")


def _now() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _title(meta: dict) -> str | None:
    if not isinstance(meta, dict) or not isinstance(meta.get("title"), str | None):
        raise _invalid("session meta must be an object, its title a string")
    return meta.get("title")


def _run_fields(fields: dict) -> dict:
    reserved = [key for key in _RESERVED_RUN if key in fields]
    if reserved:
        raise _invalid(f"run fields cannot be set: {', '.join(reserved)}")
    for key in _RUN_COLUMNS[:-1]:
        optional = key not in _REQUIRED_RUN
        if key in fields and not isinstance(fields[key], str | None if optional else str):
            raise _invalid(f"run {key} must be a string")
    if "pending_approvals" in fields:
        count = fields["pending_approvals"]
        if type(count) is not int or count < 0:
            raise _invalid("pending_approvals must be a non-negative integer")
    return _accept(fields)


def _checkpoint_row(checkpoint: dict) -> dict:
    unknown = checkpoint.keys() - set(_CHECKPOINT_KEYS)
    missing = {"thread_id", "checkpoint_id"} - checkpoint.keys()
    if unknown or missing:
        raise _invalid(f"invalid checkpoint: missing {missing}, unknown {unknown}")
    defaults = {"checkpoint_ns": "", "parent_checkpoint_id": None, "type": None, "metadata": {}}
    row = {**defaults, **checkpoint, "checkpoint": _payload(checkpoint, "checkpoint")}
    if not isinstance(row["metadata"], dict):
        raise _invalid("checkpoint metadata must be an object")
    row["metadata"] = _accept(row["metadata"])
    return {key: row[key] for key in _CHECKPOINT_KEYS}


def _write_row(write: dict) -> dict:
    row = {"checkpoint_ns": "", "task_path": "", "type": None, **write}
    if row.keys() != _WRITE_KEYS:
        raise _invalid(f"each write needs exactly {', '.join(sorted(_WRITE_KEYS))}")
    if type(row["idx"]) is not int:
        raise _invalid("write idx must be an integer")
    return {**row, "value": _payload(row, "value")}


class InMemoryStateStore:
    """For tests and development. fail_commits and fail_memory_write simulate an outage."""

    def __init__(self):
        self.fail_commits = False
        self.fail_memory_write = False
        # Dicts keep creation order, which breaks ties between equal timestamps as L4 does.
        self._sessions: dict[str, dict] = {}
        self._runs: dict[str, dict] = {}
        self._events: dict[str, list[dict]] = {}
        self._commits: dict[str, tuple[str, list[int]]] = {}
        self._checkpoints: dict[tuple[str, str, str], dict] = {}
        self._writes: dict[tuple[str, str, str, str, int], dict] = {}
        self._messages: list[dict] = []
        self._facts: list[dict] = []

    async def available(self) -> bool:
        return True

    async def aclose(self) -> None:
        pass

    def _session(self, session_id: str) -> dict:
        session = self._sessions.get(session_id)
        if session is None:
            raise StateNotFound(f"no session: {session_id}")
        return session

    def _run(self, run_id: str) -> dict:
        run = self._runs.get(run_id)
        if run is None:
            raise StateNotFound(f"no run: {run_id}")
        return run

    async def session_create(self, meta: dict) -> str:
        _title(meta)
        meta, session_id, now = _accept(meta), str(uuid.uuid4()), _now()
        self._sessions[session_id] = {
            "session_id": session_id, "meta": meta, "created_at": now, "updated_at": now}
        return session_id

    async def session_get(self, id: str) -> dict | None:
        session = self._sessions.get(id)
        return None if session is None else _copy(session)

    async def session_list(self) -> list[dict]:
        listed = []
        for session_id, session in self._sessions.items():
            runs = [r for r in self._runs.values() if r["session_id"] == session_id]
            main = [r for r in runs if r["parent_run_id"] is None]
            # Reversed, so that of equal timestamps the one created later wins.
            latest = max(reversed(main), key=lambda r: r["created_at"], default=None)
            listed.append({
                **session,
                "title": session["meta"].get("title"),
                "latest_run": None if latest is None else {
                    key: latest[key] for key in ("run_id", "status", "pause_reason", "loop")},
                "pending_approvals": sum(r["pending_approvals"] for r in runs),
            })
        listed.reverse()
        listed.sort(key=lambda s: s["updated_at"], reverse=True)  # stable
        return _copy(listed)

    async def session_update(self, id: str, meta: dict) -> None:
        _title(meta)
        meta = _accept(meta)
        self._session(id).update(meta=meta, updated_at=_now())

    async def run_create(self, run: dict) -> str:
        fields = _run_fields(run)
        missing = [key for key in _REQUIRED_RUN if key not in fields]
        if missing:
            raise _invalid(f"run is missing {', '.join(missing)}")
        session = self._session(fields["session_id"])
        run_id, now = str(uuid.uuid4()), _now()
        self._runs[run_id] = {
            "parent_run_id": None, "pause_reason": None, "loop": None, "pending_approvals": 0,
            **fields, "run_id": run_id, "created_at": now, "updated_at": now}
        session["updated_at"] = now
        return run_id

    async def run_get(self, id: str) -> dict | None:
        run = self._runs.get(id)
        return None if run is None else _copy(run)

    async def run_list(
        self, session_id: str | None = None, status: str | list[str] | None = None
    ) -> list[dict]:
        statuses = [status] if isinstance(status, str) else status
        runs = [
            r for r in self._runs.values()
            if (session_id is None or r["session_id"] == session_id)
            and (statuses is None or r["status"] in statuses)
        ]
        return _copy(sorted(runs, key=lambda r: r["created_at"]))

    async def commit(
        self, commit_id: str, run_id: str, *, run_fields: dict | None = None,
        events: Sequence[dict] = (), checkpoint: dict | None = None,
        writes: Sequence[dict] = (),
    ) -> list[int]:
        if self.fail_commits:
            raise StateUnavailable("fail_commits is set")
        if commit_id in self._commits:
            done_run, seqs = self._commits[commit_id]
            if done_run != run_id:
                raise StateError("CONFLICT", f"commit_id already used by another run: {commit_id}")
            return list(seqs)
        # Everything is checked before anything changes: a commit is one transaction.
        run = self._run(run_id)
        fields = _run_fields(run_fields or {})
        if "session_id" in fields:
            raise _invalid("a run's session_id cannot be changed")
        for event in events:
            if set(event) != _EVENT_KEYS or not all(
                    isinstance(event[key], str) for key in ("type", "ts")):
                raise _invalid("each event needs exactly type, ts, data")
        new_events = _accept(list(events))
        cp = None if checkpoint is None else _checkpoint_row(checkpoint)
        rows = [_write_row(write) for write in writes]

        now = _now()
        run.update(fields, updated_at=now)
        self._session(run["session_id"])["updated_at"] = now
        log = self._events.setdefault(run_id, [])
        seqs = list(range(len(log) + 1, len(log) + 1 + len(new_events)))
        log.extend({"seq": seq, **event} for seq, event in zip(seqs, new_events))
        if cp is not None:
            key = (cp["thread_id"], cp["checkpoint_ns"], cp["checkpoint_id"])
            created = self._checkpoints.get(key, {}).get("created_at", now)
            self._checkpoints[key] = {**cp, "created_at": created}
        for row in rows:
            key = (row["thread_id"], row["checkpoint_ns"], row["checkpoint_id"],
                   row["task_id"], row["idx"])
            # A negative idx (a special channel) replaces; otherwise the first one wins.
            if row["idx"] < 0 or key not in self._writes:
                self._writes[key] = row
        self._commits[commit_id] = (run_id, seqs)
        return list(seqs)

    async def events_read(self, run_id: str, after_seq: int, limit: int = 500) -> list[dict]:
        self._run(run_id)
        if limit < 1:
            raise _invalid("limit must be at least 1")
        found = [e for e in self._events.get(run_id, []) if e["seq"] > after_seq]
        return _copy(found[:limit])

    async def checkpoint_get(
        self, thread_id: str, ns: str = "", checkpoint_id: str | None = None
    ) -> dict | None:
        ids = [
            cid for thread, namespace, cid in self._checkpoints
            if (thread, namespace) == (thread_id, ns) and checkpoint_id in (None, cid)
        ]
        if not ids:
            return None
        key = (thread_id, ns, max(ids))
        writes = sorted(
            (w for k, w in self._writes.items() if k[:3] == key),
            key=lambda w: (w["task_id"], w["idx"]))
        return {
            **self._checkpoint_out(key),
            "pending_writes": [
                {name: w[name]
                 for name in ("task_id", "task_path", "idx", "channel", "type", "value")}
                for w in writes],
        }

    def _checkpoint_out(self, key: tuple[str, str, str]) -> dict:
        row = self._checkpoints[key]
        return {**row, "metadata": _copy(row["metadata"])}

    async def checkpoint_list(
        self, thread_id: str, ns: str | None = None, before: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        if limit is not None and limit < 1:
            raise _invalid("limit must be at least 1")
        keys = [
            key for key in self._checkpoints
            if key[0] == thread_id and (ns is None or key[1] == ns)
            and (before is None or key[2] < before)
        ]
        keys.sort(key=lambda key: key[1])
        keys.sort(key=lambda key: key[2], reverse=True)
        return [self._checkpoint_out(key) for key in keys[:limit]]

    async def thread_delete(self, thread_id: str) -> int:
        doomed = [key for key in self._checkpoints if key[0] == thread_id]
        for key in doomed:
            del self._checkpoints[key]
        for key in [key for key in self._writes if key[0] == thread_id]:
            del self._writes[key]
        return len(doomed)

    async def memory_write(
        self, scope: str, content: str, kind: str = "event", metadata: dict | None = None
    ) -> dict:
        if self.fail_memory_write:
            raise StateUnavailable("fail_memory_write is set")
        if kind not in _MEMORY_KINDS:
            raise _invalid(f"unknown kind: {kind}")
        metadata = _accept(metadata or {})
        role = metadata.get("role")
        if not isinstance(role, str | None):
            raise _invalid("role must be a string")
        if kind == "fact":  # searchable, not part of the log
            if not (content and scope):
                raise _invalid("a fact needs content and a scope")
            self._facts.append({"scope": scope, "statement": content})
            return {"uri": f"memory://fact/{len(self._facts)}"}
        prefix = "session:"
        message_id = len(self._messages) + 1
        self._messages.append({
            "id": message_id,
            "session_id": scope.removeprefix(prefix) if scope.startswith(prefix) else None,
            "role": "system" if role is None else role,
            "content": content,
            "scope": scope,
            "kind": kind,
            "consolidated": 0,
            "metadata": metadata,
            "created_at": _now(),
        })
        return {"id": message_id}

    async def memory_list(
        self, scope: str, kind: str | None = None, metadata_filter: dict | None = None,
        after_id: int | None = None, limit: int = 100,
    ) -> list[dict]:
        wanted = metadata_filter or {}
        for key, value in wanted.items():
            if not _FILTER_KEY.fullmatch(key) or not isinstance(value, (str, int, float)):
                raise _invalid(f"invalid metadata filter: {key!r}")
        if limit < 1:
            raise _invalid("limit must be at least 1")
        found = [
            m for m in self._messages
            if m["scope"] == scope
            and (kind is None or m["kind"] == kind)
            and (after_id is None or m["id"] > after_id)
            and all(m["metadata"].get(key) == value for key, value in wanted.items())
        ]
        return _copy(found[:limit])


# -- over MCP --------------------------------------------------------------------------

_CALL_TIMEOUT = 60.0  # above L3's own tool timeout, so that its TIMEOUT arrives first
_CONNECT_TIMEOUT = 5.0
_PROBE_TIMEOUT = 5.0
_MAX_REQUEST = 4 * 1024 * 1024  # L3 keeps the MCP SDK's limit on a request body
_ENVELOPE = 1024  # room for the JSON-RPC around the arguments
# The codes the MCP SDK makes up for a broken transport: a closed connection, an HTTP error,
# an ended session, an unreadable answer. An error reply with any other code is the server's
# answer to this one request, over a connection that works.
_TRANSPORT_ERRORS = (
    CONNECTION_CLOSED, REQUEST_TIMEOUT, INTERNAL_ERROR, INVALID_REQUEST, PARSE_ERROR)
_REPLY_CODES = {INVALID_PARAMS: "INVALID_ARGUMENT", METHOD_NOT_FOUND: "METHOD_NOT_FOUND"}


def is_error_reply(error: Exception) -> bool:
    return isinstance(error, MCPError) and error.code not in _TRANSPORT_ERRORS


def _too_large(error: Exception, size: int) -> bool:
    """Whether L3 refused a request for its size. The SDK drops the 413 and says only that
    the server returned an error response."""
    return (isinstance(error, MCPError) and error.code == INTERNAL_ERROR
            and size > _MAX_REQUEST - _ENVELOPE)


def _b64(record: dict, key: str) -> dict:
    return {**record, key: base64.b64encode(_payload(record, key)).decode("ascii")}


def _unb64(record: dict, key: str) -> dict:
    return {**record, key: base64.b64decode(record[key])}


def _checkpoint_in(record: dict) -> dict:
    out = _unb64(record, "checkpoint")
    if "pending_writes" in out:
        out["pending_writes"] = [_unb64(write, "value") for write in out["pending_writes"]]
    return out


def _tool_error(text: str) -> StateError:
    """The exception for the text of an isError result: L3's JSON {code, message, hint}."""
    try:
        error = json.loads(text)
        code, message, hint = error["code"], error["message"], error.get("hint", "")
    except (ValueError, TypeError, KeyError, AttributeError):
        return StateError("INTERNAL", text)  # not from a tool: e.g. fastmcp's own refusal
    if code == "NOT_FOUND":
        return StateNotFound(message, hint)
    if code in ("SOURCE_UNAVAILABLE", "TIMEOUT"):
        return StateUnavailable(message, hint, code)
    return StateError(code, message, hint)


class _Connection:
    def __init__(self, client: Client):
        self.client = client
        self.calls = 0  # in flight
        self.retired = False  # no new calls; closed when the last one finishes


class L3StateStore:
    """L3's state and memory tools over one long-lived connection to /state-mcp.

    The connection is opened on first use. A call that fails in transport raises
    StateUnavailable and retires the connection: the next call opens another, while the calls
    still in flight finish on the old one. A retry is left to the caller. A timed-out call, a
    request L3 refuses for its size, a JSON-RPC error reply and a tool's own error leave the
    connection in use. An error reply raises a plain StateError: trying again cannot help.
    """

    def __init__(self, url: str):
        self._url = url
        self._current: _Connection | None = None
        self._open: set[_Connection] = set()  # the current one and the retired ones in use
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def _client(self) -> Client | None:
        return None if self._current is None else self._current.client

    async def _acquire(self) -> _Connection:
        async with self._lock:
            if self._closed:
                raise StateUnavailable("the state store is closed")
            if self._current is None:
                client = Client(self._url, init_timeout=_CONNECT_TIMEOUT)
                try:
                    await client.__aenter__()  # closed by _close, from whichever task
                except asyncio.CancelledError:  # nobody else would close it
                    with contextlib.suppress(Exception):
                        await client.close()
                    raise
                self._current = _Connection(client)
                self._open.add(self._current)
            self._current.calls += 1
            return self._current

    def _retire(self, connection: _Connection) -> None:
        connection.retired = True
        if self._current is connection:
            self._current = None

    async def _release(self, connection: _Connection) -> None:
        connection.calls -= 1
        if connection.retired and connection.calls == 0:
            await self._close(connection)

    async def _close(self, connection: _Connection) -> None:
        if connection not in self._open:
            return
        self._open.discard(connection)
        with contextlib.suppress(Exception):  # it may be broken already
            await connection.client.close()

    async def aclose(self) -> None:
        """Close for good, ending any call still in flight with StateUnavailable."""
        self._closed = True
        async with self._lock:  # a connection being opened now is closed too
            for connection in list(self._open):
                self._retire(connection)
                await self._close(connection)

    async def _call(self, tool: str, args: dict, timeout: float | None = None) -> dict:
        size = len(_wire_json(args).encode())  # a bad value is the caller's error
        failed = f"{tool} at {self._url} failed"
        try:
            connection = await self._acquire()
        except StateError:
            raise
        except Exception as error:
            raise StateUnavailable(f"{failed}: {error}") from error
        try:
            result = await connection.client.call_tool(
                tool, args, timeout=timeout or _CALL_TIMEOUT, raise_on_error=False)
        except Exception as error:
            if _too_large(error, size):
                raise StateError("TOO_LARGE", f"{tool}: {size} bytes is more than L3 takes",
                                 "checkpoint 太大") from error
            if isinstance(error, MCPError) and error.code == REQUEST_TIMEOUT:
                raise StateUnavailable(f"{failed}: {error}", code="TIMEOUT") from error
            if is_error_reply(error):
                code = _REPLY_CODES.get(error.code, "INTERNAL")
                raise StateError(code, f"{failed}: {error}") from error
            self._retire(connection)
            raise StateUnavailable(f"{failed}: {error}") from error
        finally:
            await self._release(connection)
        if result.is_error:
            raise _tool_error("".join(getattr(part, "text", "") for part in result.content))
        return result.structured_content

    async def available(self) -> bool:
        # A read that goes through to L4; a ping would only tell that L3 is up.
        try:
            await self._call("state_run_get", {"run_id": "-"}, _PROBE_TIMEOUT)
        except StateNotFound:
            return True
        except Exception:
            return False
        return True

    async def session_create(self, meta: dict) -> str:
        return (await self._call("state_session_create", {"meta": meta}))["session_id"]

    async def session_get(self, id: str) -> dict | None:
        try:
            return await self._call("state_session_get", {"session_id": id})
        except StateNotFound:
            return None

    async def session_list(self) -> list[dict]:
        return (await self._call("state_session_list", {}))["sessions"]

    async def session_update(self, id: str, meta: dict) -> None:
        await self._call("state_session_update", {"session_id": id, "meta": meta})

    async def run_create(self, run: dict) -> str:
        return (await self._call("state_run_create", {"run": run}))["run_id"]

    async def run_get(self, id: str) -> dict | None:
        try:
            return await self._call("state_run_get", {"run_id": id})
        except StateNotFound:
            return None

    async def run_list(
        self, session_id: str | None = None, status: str | list[str] | None = None
    ) -> list[dict]:
        args = {"session_id": session_id, "status": status}
        return (await self._call("state_run_list", args))["runs"]

    async def commit(
        self, commit_id: str, run_id: str, *, run_fields: dict | None = None,
        events: Sequence[dict] = (), checkpoint: dict | None = None,
        writes: Sequence[dict] = (),
    ) -> list[int]:
        args = {
            "commit_id": commit_id,
            "run_id": run_id,
            "run_fields": run_fields,
            "events": list(events),
            "checkpoint": None if checkpoint is None else _b64(checkpoint, "checkpoint"),
            "writes": [_b64(write, "value") for write in writes],
        }
        return (await self._call("state_commit", args))["seqs"]

    async def events_read(self, run_id: str, after_seq: int, limit: int = 500) -> list[dict]:
        args = {"run_id": run_id, "after_seq": after_seq, "limit": limit}
        return (await self._call("state_events_read", args))["events"]

    async def checkpoint_get(
        self, thread_id: str, ns: str = "", checkpoint_id: str | None = None
    ) -> dict | None:
        args = {"thread_id": thread_id, "checkpoint_ns": ns, "checkpoint_id": checkpoint_id}
        found = await self._call("state_checkpoint_get", args)
        # No checkpoint is {"checkpoint": null}; a found one has its bytes there.
        return None if found["checkpoint"] is None else _checkpoint_in(found)

    async def checkpoint_list(
        self, thread_id: str, ns: str | None = None, before: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        args = {"thread_id": thread_id, "checkpoint_ns": ns, "before": before, "limit": limit}
        found = await self._call("state_checkpoint_list", args)
        return [_checkpoint_in(checkpoint) for checkpoint in found["checkpoints"]]

    async def thread_delete(self, thread_id: str) -> int:
        return (await self._call("state_thread_delete", {"thread_id": thread_id}))["deleted"]

    async def memory_write(
        self, scope: str, content: str, kind: str = "event", metadata: dict | None = None
    ) -> dict:
        args = {"scope": scope, "content": content, "kind": kind, "metadata": metadata}
        return await self._call("memory_write", args)

    async def memory_list(
        self, scope: str, kind: str | None = None, metadata_filter: dict | None = None,
        after_id: int | None = None, limit: int = 100,
    ) -> list[dict]:
        args = {"scope": scope, "kind": kind, "metadata_filter": metadata_filter,
                "after_id": after_id, "limit": limit}
        return (await self._call("memory_list", args))["messages"]
