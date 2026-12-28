"""A stand-in for an MCP server such as L3's /mcp: a few tools that record their calls.

code_edit behaves as L3's (agentknow/modules/code/edit.py) for what L2 relies on: a dry run
changes nothing and returns base_hashes, and applying with a stale expected_hash is a
CONFLICT. Its files live in memory, and "editing" one replaces its whole content.
"""

import difflib
import functools
import hashlib
import inspect
import json

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from fake_state_mcp import LoopbackMcpServer

HUGE = 2_000_000
WIDE = "中😀é" * 10_000  # 30000 characters, 90000 bytes


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _error(code: str, message: str, hint: str = "") -> ToolError:
    return ToolError(json.dumps(
        {"code": code, "message": message, "hint": hint}, ensure_ascii=False))


class FakeMcpServer(LoopbackMcpServer):
    def __init__(self):
        super().__init__()
        self.files = {name: f"def f():\n    return {n}\n"
                      for n, name in enumerate(("app.py", "a.py", "b.py"), 1)}
        self.edits: list[str] = []  # the files changed, one entry per applied edit
        self.stall = None  # a coroutine function every call but memory_context waits for first
        self.memory_stall = None  # the same for memory_context
        # What memory_context answers, or the exception it raises.
        self.memory_context = {"facts": [], "instructions": [], "truncated": False}
        self._calls: list[tuple[str, dict]] = []

    def calls(self, name: str, **match) -> list[dict]:
        """The arguments, defaults filled in, of the calls of name that match."""
        return [args for tool, args in self._calls
                if tool == name and all(args.get(k) == v for k, v in match.items())]

    def build(self) -> FastMCP:
        server = FastMCP("fake-mcp")

        def tool(handler):
            signature = inspect.signature(handler)

            @functools.wraps(handler)
            async def run(*args, **kwargs):
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                self._calls.append((handler.__name__, dict(bound.arguments)))
                stall = self.memory_stall if handler.__name__ == "memory_context" else self.stall
                if stall is not None:
                    await stall()
                return await handler(*args, **kwargs)

            server.tool(run)
            return run

        @tool
        async def search(query: str = "", limit: int = 5) -> dict:
            """Search the index."""
            return {"hits": [query], "truncated": False}

        @tool
        async def code_edit(
                uri: str, op: str, dry_run: bool = False, new_code: str | None = None,
                expected_hash: str | None = None) -> dict:
            path = uri.removeprefix("code://").partition("#")[0].partition("/")[2]
            if path not in self.files:
                raise _error("NOT_FOUND", f"no such file: {path}")
            before = self.files[path]
            after = "" if new_code is None else new_code
            if expected_hash is not None and expected_hash != _sha256(before):
                raise _error("CONFLICT", f"{path} has changed", "請重新讀取檔案再修改")
            if not dry_run:
                self.files[path] = after
                self.edits.append(path)
            diff = "".join(difflib.unified_diff(
                before.splitlines(True), after.splitlines(True), path, path))
            return {
                "edit_id": None if dry_run else f"edit-{len(self.edits)}", "op": op,
                "dry_run": dry_run, "diff": diff, "truncated": False, "files": [path],
                "base_hashes": {path: _sha256(before)}, "new_hashes": {path: _sha256(after)},
                "reindex": None}

        @tool
        async def memory_write(scope: str, content: str) -> dict:
            return {"id": 1}

        @tool
        async def memory_list(scope: str) -> dict:
            return {"messages": []}

        @tool
        async def memory_context(session_id: str) -> dict:
            if isinstance(self.memory_context, Exception):
                raise self.memory_context
            return self.memory_context

        @tool
        async def state_commit(commit_id: str) -> dict:
            return {"seqs": []}

        @tool
        async def boom(size: int = 0) -> dict:
            raise _error("NOT_FOUND", "x" * size or "nothing there", "look elsewhere")

        @tool
        async def wide() -> str:
            return WIDE

        @tool
        async def purge(dry_run: bool = False) -> dict:
            return {}

        @tool
        async def huge() -> str:
            return "x" * HUGE

        return server
