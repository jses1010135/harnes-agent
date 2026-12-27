"""`python -m agentknow.cli`: list and call the tools of a running server.

Exit codes: 0 done, 1 the tool gave an error (its JSON is printed), 2 a usage error or the
server cannot be reached, 130 interrupted (Ctrl+C), 141 stdout was closed (as by
`| head`), as a shell reports a process that SIGPIPE ended.
"""

import argparse
import asyncio
import json
import os
import sys

import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

DEFAULT_URL = "http://127.0.0.1:8600/admin-mcp"
_EXIT_TOOL_ERROR = 1
_EXIT_USAGE = 2
_EXIT_INTERRUPTED = 130
_EXIT_BROKEN_PIPE = 141  # 128 + SIGPIPE
_UNKNOWN_TOOL = "Unknown tool:"  # how fastmcp answers a call of a tool it does not have
_MAX_REASON_CHARS = 300


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # argparse would print the whole usage as well
        raise _UsageError(message)


def _value(text: str):
    """The text as JSON, or as it is."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _arguments(text: str, pairs: list[str]) -> dict:
    try:
        arguments = json.loads(text)
    except ValueError as error:
        raise _UsageError(f"--json is not JSON: {error}") from None
    if not isinstance(arguments, dict):
        raise _UsageError("--json must be an object")
    for pair in pairs:
        key, equals, value = pair.partition("=")
        if not key or not equals:
            raise _UsageError(f"not k=v: {pair!r}")
        arguments[key] = _value(value)
    return arguments


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(prog="python -m agentknow.cli", description="L3 command line client")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"default: {DEFAULT_URL}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list the tool names")
    call = commands.add_parser("call", help="call a tool")
    call.add_argument("tool")
    call.add_argument("pairs", nargs="*", metavar="k=v", help="a value is JSON or a string")
    call.add_argument("--json", default="{}", help="arguments as a JSON object")
    # argparse does not take k=v pairs on both sides of --json; they come back as extra.
    args, extra = parser.parse_known_args(argv)
    if extra and (args.command != "call" or any(e.startswith("-") for e in extra)):
        raise _UsageError(f"unrecognized arguments: {' '.join(extra)}")
    if args.command == "call":
        args.arguments = _arguments(args.json, args.pairs + extra)
    return args


def _http_client(**options) -> httpx2.AsyncClient:
    # trust_env=False: a proxy from the environment must not come between us and loopback.
    options.setdefault("timeout", httpx2.Timeout(30.0, read=None))
    return httpx2.AsyncClient(trust_env=False, **options)


def _print_json(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


async def _run(args: argparse.Namespace) -> int:
    transport = StreamableHttpTransport(args.url, httpx_client_factory=_http_client)
    async with Client(transport) as client:
        if args.command == "list":
            for tool in await client.list_tools():
                print(tool.name)
            return 0
        result = await client.call_tool(args.tool, args.arguments, raise_on_error=False)
    if not result.is_error:
        _print_json(result.structured_content)
        return 0
    _print_json(error_of(result.content[0].text if result.content else ""))
    return _EXIT_TOOL_ERROR


def error_of(text: str) -> dict:
    """A tool's error is its JSON; any other text comes from fastmcp itself: NOT_FOUND if
    it has no such tool, INTERNAL otherwise."""
    try:
        error = json.loads(text)
    except ValueError:
        error = None
    if isinstance(error, dict) and "code" in error:
        return error
    code = "NOT_FOUND" if text.startswith(_UNKNOWN_TOOL) else "INTERNAL"
    return {"code": code, "message": text, "hint": ""}


def _one_line(text: str) -> str:
    return " ".join(text.split())[:_MAX_REASON_CHARS]


def main(argv: list[str] | None = None) -> int:
    # A console that cannot show a character must not turn a result into a traceback.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    try:
        args = _parse(argv)
    except _UsageError as error:
        print(f"agentknow.cli: {_one_line(str(error))}", file=sys.stderr)
        return _EXIT_USAGE
    try:
        code = asyncio.run(_run(args))
        sys.stdout.flush()  # here, so that a closed stdout is caught below
        return code
    except KeyboardInterrupt:
        print("agentknow.cli: interrupted", file=sys.stderr)
        return _EXIT_INTERRUPTED
    except BrokenPipeError:
        # Python's advice: point stdout at devnull, or flushing it at exit fails again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return _EXIT_BROKEN_PIPE
    except Exception as error:
        reason = _one_line(f"{type(error).__name__}: {error}")
        print(f"agentknow.cli: cannot talk to {args.url}: {reason}", file=sys.stderr)
        return _EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
