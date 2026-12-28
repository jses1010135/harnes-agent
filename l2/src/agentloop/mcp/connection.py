"""One long-lived MCP client connection to one server, shared by concurrent calls.

The connection is opened on first use. An operation that fails in transport retires it: the
next one opens another, while those still in flight finish on the old one. A timeout, a
JSON-RPC error reply and a tool's own error leave it in use. Nothing is retried here.
"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from fastmcp import Client
from mcp import MCPError
from mcp_types import (
    CONNECTION_CLOSED,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    PARSE_ERROR,
    REQUEST_TIMEOUT,
)

from agentloop.mcp.urls import without_secrets

CONNECT_TIMEOUT = 5.0
# The codes the MCP SDK makes up for a broken transport: a closed connection, an HTTP error,
# an ended session, an unreadable answer. An error reply with any other code is the server's
# answer to this one request, over a connection that works.
_TRANSPORT_ERRORS = (
    CONNECTION_CLOSED, REQUEST_TIMEOUT, INTERNAL_ERROR, INVALID_REQUEST, PARSE_ERROR)


def is_timeout(error: Exception) -> bool:
    return isinstance(error, MCPError) and error.code == REQUEST_TIMEOUT


def is_error_reply(error: Exception) -> bool:
    return isinstance(error, MCPError) and error.code not in _TRANSPORT_ERRORS


class ConnectFailed(Exception):
    """No connection could be had, so nothing was sent."""


class _Connection:
    def __init__(self, client: Client):
        self.client = client
        self.calls = 0  # in flight
        self.retired = False  # no new calls; closed when the last one finishes


class McpConnection:
    def __init__(self, url: str, client_class: type[Client] = Client):
        self._url = url
        self._client_class = client_class
        self._current: _Connection | None = None
        self._open: set[_Connection] = set()  # the current one and the retired ones in use
        self._lock = asyncio.Lock()
        self._closed = False

    @property
    def client(self) -> Client | None:
        return None if self._current is None else self._current.client

    def explain(self, error: BaseException) -> str:
        """The text of an error of this connection, fit to be shown or logged: it can repeat
        the URL, credentials included."""
        return without_secrets(str(error), self._url)

    async def run(
        self, operation: Callable[[Client], Awaitable[Any]], *,
        keeps: Callable[[Exception], bool] = lambda error: False,
    ) -> Any:
        """operation(client). Raises ConnectFailed, or what operation raised; keeps names
        further errors of it that say nothing against the connection."""
        try:
            connection = await self._acquire()
        except ConnectFailed:
            raise
        except Exception as error:
            raise ConnectFailed(str(error)) from error
        try:
            return await operation(connection.client)
        except Exception as error:
            if not (is_timeout(error) or is_error_reply(error) or keeps(error)):
                self._retire(connection)
            raise
        finally:
            await self._release(connection)

    async def _acquire(self) -> _Connection:
        async with self._lock:
            if self._closed:
                raise ConnectFailed("the connection is closed")
            if self._current is None:
                client = self._client_class(self._url, init_timeout=CONNECT_TIMEOUT)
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
        """Close for good, ending any operation still in flight."""
        self._closed = True
        async with self._lock:  # a connection being opened now is closed too
            for connection in list(self._open):
                self._retire(connection)
                await self._close(connection)
