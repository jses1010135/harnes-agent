"""Who may talk to L2. There is no login, so a page in the user's browser must not reach it
unless its origin is listed: not by a request to loopback, and not by a DNS name that it makes
point there."""

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_READING = ("GET", "HEAD", "OPTIONS")
_PREFLIGHT = {
    "access-control-allow-methods": "GET, POST, PATCH",
    "access-control-allow-headers": "Content-Type, Last-Event-ID",
    "access-control-max-age": "600",
}


def _own_hosts(port: int) -> frozenset[str]:
    bare = _LOOPBACK_NAMES if port == 80 else ()  # browsers leave out the default port
    return frozenset((*(f"{name}:{port}" for name in _LOOPBACK_NAMES), *bare))


class Guard:
    """Plain ASGI, before every route, so that event streams pass unbuffered.

    Refused are: a Host that is not L2's own (403); an Origin that is neither L2's own nor
    listed, and a cross-site request that names none (403); a body that is not declared as
    JSON (415), as a page can send any other without asking first; and WebSockets. Clients
    that are not browsers send no Origin. A listed origin gets CORS answers, without credentials.
    """

    def __init__(self, app: ASGIApp, port: int, allowed_origins: list[str]):
        self._app = app
        self._hosts = _own_hosts(port)
        self._own = frozenset(f"http://{host}" for host in self._hosts)
        self._listed = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origins = headers.getlist("origin")
        listed = len(origins) == 1 and origins[0] in self._listed
        refusal = self._refusal(scope["method"], headers, origins, listed)
        allow = origins[0] if listed and (refusal is None or refusal[0] != 403) else None

        async def answer(message: Message) -> None:
            if message["type"] == "http.response.start":
                answered = MutableHeaders(scope=message)
                answered.append("vary", "Origin")
                if allow is not None:
                    answered["access-control-allow-origin"] = allow
            await send(message)

        if refusal is not None:
            status, detail = refusal
            await JSONResponse({"detail": detail}, status)(scope, receive, answer)
        elif listed and scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            await Response(status_code=204, headers=_PREFLIGHT)(scope, receive, answer)
        else:
            await self._app(scope, receive, answer)

    def _refusal(self, method: str, headers: Headers, origins: list[str],
                 listed: bool) -> tuple[int, str] | None:
        """(status, detail) of a request that must not be served."""
        hosts = headers.getlist("host")
        if len(hosts) != 1 or hosts[0].lower() not in self._hosts:
            return 403, "host not allowed"
        if origins and not listed and not (len(origins) == 1 and origins[0] in self._own):
            return 403, "origin not allowed"
        if not listed and "cross-site" in headers.getlist("sec-fetch-site"):
            return 403, "cross-site request not allowed"
        if method not in _READING and not _json_or_empty(headers):
            return 415, "Content-Type must be application/json"
        return None


def _json_or_empty(headers: Headers) -> bool:
    types = headers.getlist("content-type")
    if types:
        return all(t.partition(";")[0].strip().lower() == "application/json" for t in types)
    return "transfer-encoding" not in headers and headers.get("content-length", "0") == "0"
