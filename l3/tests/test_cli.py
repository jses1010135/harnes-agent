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
