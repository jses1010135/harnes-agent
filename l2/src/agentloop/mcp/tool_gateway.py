"""The MCP servers' tools as the agent sees them (D10, D17).

A tool is named {server}__{tool}. Hidden tools are not listed and are refused if called.
needs_approval only answers the question; asking the user is the loop's job.
A server not listed since it was last down is listed again, in passing, at most once per
retry_interval, or as soon as a call to it is answered.
"""

import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from fnmatch import fnmatchcase
from typing import Any, Literal, TypedDict

from agentloop.config import McpServerConfig
from agentloop.mcp.connection import McpConnection, is_error_reply, is_timeout

log = logging.getLogger(__name__)

# L3's own rules hold on every server, whatever l2.yaml says of it: L3 can be configured
# under any name.
_L3_HIDDEN = ("memory_write", "memory_list", "state_*")
_EDIT_TOOL = "code_edit"  # always needs approval; its dry run changes nothing
_L3 = "l3"

_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}")  # what the model API takes as a tool name
_MAX_TEXT = 20000
_CALL_TIMEOUT = 60.0  # above L3's own tool timeout, so that its TIMEOUT arrives first
_LIST_TIMEOUT = 15.0
_RETRY_INTERVAL = 10.0


Claim = Callable[[], Awaitable[dict]]  # see ToolGateway.call


class ToolInfo(TypedDict):
    name: str  # {server}__{tool}
    server: str
    tool: str
    description: str
    input_schema: dict
    approval: Literal["always", "unless_dry_run", "never"]


class ToolErrorInfo(TypedDict):
    code: str
    message: str
    hint: str


class ToolResult(TypedDict):
    text: str
    is_error: bool
    error: ToolErrorInfo | None


class ToolCallError(Exception):
    """A call_raw that failed; result is what call() would have returned."""

    def __init__(self, result: ToolResult):
        super().__init__(result["text"])
        self.result = result


class CallWithdrawn(Exception):
    """Raised by a claim: the call is not to be sent after all."""


def truncated(text: str) -> str:
    if len(text) <= _MAX_TEXT:
        return text
    return f"{text[:_MAX_TEXT]}…（已截斷，共 {len(text)} 字元）"


def _failure(code: str, message: str, hint: str = "") -> ToolResult:
    text = f"錯誤 {code}: {message}" + (f"（{hint}）" if hint else "")
    error = ToolErrorInfo(code=code, message=message[:_MAX_TEXT], hint=hint[:_MAX_TEXT])
    return ToolResult(text=truncated(text), is_error=True, error=error)


def _text(result: Any) -> str:
    """The result as one string: its text blocks, which hold the JSON of structured data."""
    if not result.content and result.structured_content is not None:
        return json.dumps(result.structured_content, ensure_ascii=False)
    return "\n".join(
        part.text if part.type == "text" else f"[{part.type} 內容已略過]"
        for part in result.content)


def _tool_failure(text: str) -> ToolResult:
    """For the text of an isError result: L3's JSON {code, message, hint}, or anything else."""
    try:
        error = json.loads(text)
        code, message, hint = error["code"], error["message"], error.get("hint") or ""
    except (ValueError, TypeError, KeyError, AttributeError):
        return _failure("TOOL_ERROR", text)
    return _failure(str(code), str(message), str(hint))


def _call_failure(server: str, error: Exception, said: str) -> ToolResult:
    """For a call that got no result. said is the error's text without the URL's secrets."""
    log.warning("MCP call to %s failed: %s: %s", server, type(error).__name__, said)
    if is_timeout(error):
        return _failure("TIMEOUT", f"{server} 沒有及時回應", "操作可能已經執行，重試前請先確認")
    if is_error_reply(error):
        return _failure("INVALID_ARGUMENT", f"{server} 拒絕了這次呼叫：{said}")
    return _failure("SOURCE_UNAVAILABLE", f"無法呼叫 {server}（{type(error).__name__}）")


def _matches(tool: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(fnmatchcase(tool, pattern) for pattern in patterns)


class ToolGateway:
    def __init__(self, servers: dict[str, McpServerConfig], *,
                 call_timeout: float = _CALL_TIMEOUT,
                 retry_interval: float = _RETRY_INTERVAL):
        self._servers = servers
        self._call_timeout = call_timeout
        self._connections = {name: McpConnection(cfg.url) for name, cfg in servers.items()}
        self._up = dict.fromkeys(servers, False)  # listed once, and answering
        self._known: set[str] = set()  # listed at least once
        self._stale = set(servers)  # not listed since last down
        self._tools: dict[str, dict[str, ToolInfo]] = {name: {} for name in servers}
        self._retry_interval = retry_interval
        self._tried = dict.fromkeys(servers, float("-inf"))  # when each was last listed
        self._retries: dict[str, asyncio.Task] = {}
        self._closed = False

    async def aclose(self) -> None:
        self._closed = True
        for task in self._retries.values():
            task.cancel()
        await asyncio.gather(*self._retries.values(), return_exceptions=True)
        await asyncio.gather(*(c.aclose() for c in self._connections.values()))

    async def connect(self) -> None:
        """List every server's tools. One that cannot be reached is marked down, not raised."""
        if self._servers and not self._closed:
            await asyncio.wait([self._listing(server) for server in self._servers])

    def _listing(self, server: str) -> asyncio.Task:
        """The listing of a server under way, or a new one: never two at once."""
        task = self._retries.get(server)
        if task is None or task.done():
            task = self._retries[server] = asyncio.create_task(self._discover(server))
            task.add_done_callback(lambda done: self._listed(server, done))
        return task

    def _listed(self, server: str, task: asyncio.Task) -> None:
        """A listing that raised for a reason of its own: the server stays down."""
        if task.cancelled() or task.exception() is None:
            return
        error = task.exception()
        log.error("listing the tools of MCP server %s failed: %s: %s", server,
                  type(error).__name__, self._connections[server].explain(error))
        self._down(server)

    def _rediscovery(self, server: str) -> asyncio.Task | None:
        """The listing of a server that needs one, unless the last was too recent."""
        if self._closed or server not in self._stale:
            return None
        task = self._retries.get(server)
        under_way = task is not None and not task.done()
        if not under_way and time.monotonic() - self._tried[server] < self._retry_interval:
            return None
        return self._listing(server)

    async def refresh(self) -> None:
        """List the servers that need it, and wait: for before tools()."""
        tasks = [task for server in self._servers if (task := self._rediscovery(server))]
        if tasks:
            await asyncio.wait(tasks)  # cancelling the caller leaves the listings running

    def rediscover(self) -> None:
        """The same in the background, for what does not need the result at once."""
        for server in self._servers:
            self._rediscovery(server)

    def retry_now(self) -> None:
        """Something else has come back, and the servers may have with it: those that need
        listing are listed at the next occasion, however recent the last try."""
        self._tried = dict.fromkeys(self._servers, float("-inf"))
        self.rediscover()

    async def _discover(self, server: str) -> None:
        self._tried[server] = time.monotonic()
        try:
            async with asyncio.timeout(_LIST_TIMEOUT):
                listed = await self._connections[server].run(lambda client: client.list_tools())
        except Exception as error:
            log.warning("MCP server %s is unreachable: %s: %s", server, type(error).__name__,
                        self._connections[server].explain(error))
            self._down(server)  # tools listed before stay: a call says it is down
            return
        found: dict[str, ToolInfo] = {}
        for tool in listed:
            name = f"{server}__{tool.name}"
            if self._hidden(server, tool.name):
                continue
            if not _NAME.fullmatch(name):
                log.warning("tool left out, the model API would refuse its name: %r", name)
                continue
            approval = "never"
            if self._requires_approval(server, tool.name):
                has_dry_run = "dry_run" in tool.input_schema.get("properties", {})
                safe = has_dry_run and self._dry_run_is_safe(server, tool.name)
                approval = "unless_dry_run" if safe else "always"
            found[name] = ToolInfo(
                name=name, server=server, tool=tool.name, description=tool.description or "",
                input_schema=tool.input_schema, approval=approval)
        self._up[server], self._tools[server] = True, found
        self._known.add(server)
        self._stale.discard(server)

    def _down(self, server: str) -> None:
        self._up[server] = False
        self._stale.add(server)

    def status(self) -> dict[str, bool]:
        return dict(self._up)

    def tools(self, *, for_subagent: bool = False) -> list[ToolInfo]:
        """What is known now. A server that needs listing is listed in the background:
        await refresh() first to see what that finds."""
        self.rediscover()
        return [ToolInfo(**info) for listed in self._tools.values() for info in listed.values()
                if not for_subagent or info["approval"] == "never"]

    def _hidden(self, server: str, tool: str) -> bool:
        return (_matches(tool, self._servers[server].hidden_tools)
                or _matches(tool, _L3_HIDDEN))

    def _requires_approval(self, server: str, tool: str) -> bool:
        config = self._servers[server]
        return (not config.trusted or tool == _EDIT_TOOL
                or _matches(tool, config.approval_required_tools))

    def _dry_run_is_safe(self, server: str, tool: str) -> bool:
        """code_edit of L3, or of a server trusted as L3 is: nothing else is taken at its
        word that a dry run changes nothing."""
        return tool == _EDIT_TOOL and (server == _L3 or self._servers[server].trusted)

    def _find(self, name: str) -> ToolInfo | None:
        return next((listed[name] for listed in self._tools.values() if name in listed), None)

    def _server_of(self, name: str) -> str | None:
        """The configured server whose prefix name has."""
        found = [s for s in self._servers if name.startswith(f"{s}__")]
        return max(found, key=len, default=None)

    def needs_approval(self, name: str, args: dict) -> bool:
        """D10, by the server's rules, whether or not the tool was discovered. False for what
        call() refuses anyway: a hidden tool or an unknown server."""
        info = self._find(name)
        if info is not None:
            server, tool = info["server"], info["tool"]
        else:
            server = self._server_of(name)
            tool = "" if server is None else name.removeprefix(f"{server}__")
            if not tool or self._hidden(server, tool):
                return False
        if not self._requires_approval(server, tool):
            return False
        # Only a listed tool is known to declare dry_run.
        dry_run = args.get("dry_run") is True
        return not (dry_run and info is not None and info["approval"] == "unless_dry_run")

    async def _request(self, server: str, tool: str, args: dict, claim: Claim | None) -> Any:
        async def send(client):
            sent = args if claim is None else await claim()
            return await client.call_tool_mcp(tool, sent, timeout=self._call_timeout)

        result = await self._connections[server].run(
            send, keeps=lambda error: isinstance(error, CallWithdrawn))
        self._up[server] = server in self._known  # an answer is not a listing
        if server in self._stale:  # but shows that listing it again need not wait
            self._tried[server] = float("-inf")
        return result

    async def _invoke(
        self, server: str, tool: str, args: dict, claim: Claim | None = None
    ) -> tuple[Any, ToolResult | None]:
        """(the MCP result, None), or (None or the result, why it failed)."""
        try:
            result = await self._request(server, tool, args, claim)
        except CallWithdrawn:
            raise
        except Exception as error:
            if not (is_timeout(error) or is_error_reply(error)):
                self._down(server)
            return None, _call_failure(server, error, self._connections[server].explain(error))
        return result, _tool_failure(_text(result)) if result.is_error else None

    def missing(self, name: str) -> ToolResult:
        """The result of a call to a tool that is not listed."""
        server = self._server_of(name)
        if (server is not None and not self._up[server]
                and not self._hidden(server, name.removeprefix(f"{server}__"))):
            return _failure("SOURCE_UNAVAILABLE", f"無法呼叫 {server}（尚未連線）")
        return _failure("NOT_FOUND", f"沒有這個工具：{name[:200]}")

    async def call(self, name: str, args: dict, *, claim: Claim | None = None) -> ToolResult:
        """Call a listed tool. Failures of any kind are error results, never exceptions.

        claim is awaited once the server is listed and connected, with only the sending
        after it. It gives the arguments to send in place of args, or raises CallWithdrawn,
        which is passed on and nothing is sent. Without a connection it is not called."""
        server = self._server_of(name)
        if server is not None and (task := self._rediscovery(server)):
            await asyncio.wait([task])
        info = self._find(name)
        if info is None:
            return self.missing(name)
        result, failure = await self._invoke(info["server"], info["tool"], args, claim)
        if failure is not None:
            return failure
        return ToolResult(text=truncated(_text(result)), is_error=False, error=None)

    async def call_raw(self, server: str, tool: str, args: dict) -> dict:
        """For L2's own calls, hidden tools included: the whole structured result, uncut.
        Raises ToolCallError."""
        if server not in self._servers:
            raise ToolCallError(_failure("NOT_FOUND", f"沒有這個 MCP server：{server}"))
        result, failure = await self._invoke(server, tool, args)
        if failure is not None:
            raise ToolCallError(failure)
        if result.structured_content is not None:
            return result.structured_content
        return {"result": _text(result)}
