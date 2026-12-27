"""`python -m agentknow.cli` against a running server."""

import json

import pytest

from agentknow.cli import main as cli_main
from procs import TIMEOUT, free_port


@pytest.fixture
def cli(l3_full_server, capsys):
    """cli(*args) -> (exit code, stdout) against the admin endpoint."""

    def cli(*args):
        code = cli_main(["--url", l3_full_server.url("admin-mcp"), *args])
        return code, capsys.readouterr().out

    return cli


def test_cli_list_and_call(cli):
    code, out = cli("list")
    assert code == 0 and "code_add_repo" in out.split() and len(out.split()) == 27
    code, out = cli("call", "read", "uri=http://x")
    assert code == 1 and json.loads(out)["code"] == "INVALID_ARGUMENT"


def test_cli_prints_the_structured_content(cli):
    code, out = cli("call", "memory_write", "kind=decision", "scope=project:p",
                    "content=部署在星期五")
    assert code == 0
    code, out = cli("call", "memory_list", "scope=project:p")
    assert code == 0 and "部署在星期五" in out and out.startswith("{\n  ")
    assert json.loads(out)


def test_cli_values_are_json_or_strings(cli):
    # limit=1 is a number, and the k=v pairs add to, and override, --json.
    cli("call", "memory_write", "kind=decision", "scope=project:p", "content=one")
    cli("call", "memory_write", "kind=decision", "scope=project:p", "content=two")
    code, out = cli("call", "memory_list", "--json",
                    '{"scope": "project:p", "limit": 50}', "limit=1")
    assert code == 0 and ("one" in out) != ("two" in out)
    code, out = cli("call", "memory_list", "scope=project:p", "limit=many")
    assert code == 1 and json.loads(out)["code"] == "INVALID_ARGUMENT"


def test_cli_unknown_tool(cli):
    code, out = cli("call", "no_such_tool")
    assert code == 1 and "no_such_tool" in json.loads(out)["message"]


def test_cli_ignores_a_proxy_from_the_environment(cli, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    assert cli("list")[0] == 0


@pytest.mark.parametrize("args", [
    [], ["call"], ["nothing"], ["list", "extra"], ["list", "--nope"],
    ["call", "read", "no-equals-sign"], ["call", "read", "=x"],
    ["call", "read", "--json", "{"], ["call", "read", "--json", "[1]"],
    ["call", "read", "--nope"],
])
def test_cli_usage_errors(capsys, args):
    assert cli_main(args) == 2
    out, err = capsys.readouterr()
    assert not out and len(err.splitlines()) == 1 and "Traceback" not in err


@pytest.mark.parametrize("args", [["list"], ["call", "read", "uri=x"]])
def test_cli_cannot_connect(process, args):
    # A process of its own: whatever any library prints to stderr is seen.
    child = process("-m", "agentknow.cli", "--url",
                    f"http://127.0.0.1:{free_port()}/admin-mcp", *args)
    assert child.wait(TIMEOUT) == 2
    error = child.stderr.read()
    assert len(error.splitlines()) == 1 and "Traceback" not in error, error


# --- final review: errors, Ctrl+C and a closed stdout ---

def test_cli_unknown_tool_is_not_found(cli):
    code, out = cli("call", "no_such_tool")
    assert code == 1 and json.loads(out)["code"] == "NOT_FOUND"


@pytest.mark.parametrize("text, code", [
    ("Unknown tool: 'x'", "NOT_FOUND"),
    ("Error calling tool 'read': something inside fastmcp", "INTERNAL"),
    ("", "INTERNAL"),
])
def test_cli_text_that_is_not_a_tools_json(text, code):
    from agentknow.cli import error_of
    assert error_of(text) == {"code": code, "message": text, "hint": ""}


def test_cli_tool_json_is_kept():
    from agentknow.cli import error_of
    error = {"code": "CONFLICT", "message": "m", "hint": "h"}
    assert error_of(json.dumps(error)) == error


def test_cli_ctrl_c_exits_130(tmp_path):
    import signal
    import subprocess
    import sys
    import time
    from conftest import _listen
    sock = _listen(0)  # connections are taken, and never answered
    try:
        child = subprocess.Popen(
            [sys.executable, "-m", "agentknow.cli", "--url",
             f"http://127.0.0.1:{sock.getsockname()[1]}/admin-mcp", "list"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(1.5)  # imported, and waiting for the server
        assert child.poll() is None
        child.send_signal(signal.SIGINT)
        out, err = child.communicate(timeout=TIMEOUT)
    finally:
        sock.close()
    assert child.returncode == 130
    assert not out and len(err.splitlines()) == 1 and "Traceback" not in err, err


def test_cli_closed_stdout_exits_quietly(l3_full_server):
    import os
    import subprocess
    import sys
    read, write = os.pipe()
    os.close(read)  # as `cli list | head -0` leaves it
    try:
        child = subprocess.run(
            [sys.executable, "-m", "agentknow.cli", "--url", l3_full_server.url("admin-mcp"),
             "list"], stdout=write, stderr=subprocess.PIPE, text=True, timeout=TIMEOUT)
    finally:
        os.close(write)
    assert child.returncode == 141 and child.stderr == ""
