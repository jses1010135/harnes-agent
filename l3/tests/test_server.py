"""The server's endpoints with every tool registered, and `python -m agentknow.server`."""

import json
import signal
import socket

import pytest
from fastmcp import Client

from agentknow.server import main as server_main
from procs import TIMEOUT, free_port, read_until, write_config

AGENT = {"search", "read", "browse", "index_status", "db_query", "code_symbol",
         "code_overview", "code_edit", "memory_context"}


async def names(server, endpoint):
    async with Client(server.url(endpoint)) as client:
        return {tool.name for tool in await client.list_tools()}


async def test_tool_counts(l3_full_server):
    counts = {ep: len(await names(l3_full_server, ep))
              for ep in ("mcp", "state-mcp", "admin-mcp")}
    assert counts == {"mcp": 9, "state-mcp": 14, "admin-mcp": 27}


async def test_endpoint_tools(l3_full_server):
    agent = await names(l3_full_server, "mcp")
    state = await names(l3_full_server, "state-mcp")
    assert agent == AGENT
    assert {n for n in state if not n.startswith("state_")} == {"memory_write", "memory_list"}
    assert await names(l3_full_server, "admin-mcp") == agent | state | {
        "code_add_repo", "docs_add", "index_refresh", "source_remove"}


async def test_agent_cannot_see_state_tools(l3_full_server):
    agent = await names(l3_full_server, "mcp")
    assert not any(n.startswith(("state_", "memory_w")) or n == "memory_list" for n in agent)


async def test_l4_restart_recovers(l4, l3_full_server):  # Review Focus 5
    async with Client(l3_full_server.url("state-mcp")) as client:
        l4.stop()
        result = await client.call_tool("state_session_list", {}, raise_on_error=False)
        assert result.is_error
        assert json.loads(result.content[0].text)["code"] == "SOURCE_UNAVAILABLE"
        l4.start()
        result = await client.call_tool("state_session_list", {}, raise_on_error=False)
        assert not result.is_error


# --- python -m agentknow.server ---

def test_server_refuses_version_mismatch(l4, tmp_path, caplog):
    path = write_config(tmp_path, l4.url, dim=999, port=free_port())
    assert server_main(["--config", str(path)]) == 2
    assert "StorageVersionError" in caplog.text


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5"])
def test_server_refuses_a_host_that_is_not_loopback(tmp_path, capsys, host):
    path = write_config(tmp_path, "http://127.0.0.1:1/v1", host=host)
    assert server_main(["--config", str(path)]) == 2
    assert "loopback" in capsys.readouterr().err


def test_server_with_a_bad_config(tmp_path, capsys):
    path = tmp_path / "server.yaml"
    path.write_text("dsn: postgresql://u:S3CRET@h/db\n")
    assert server_main(["--config", str(path)]) == 1
    error = capsys.readouterr().err
    assert "dsn" in error and "S3CRET" not in error


def test_server_with_a_port_in_use(l4, tmp_path, process):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        path = write_config(tmp_path, l4.url, port=taken.getsockname()[1])
        child = process("-m", "agentknow.server", "--config", path)
        assert child.wait(TIMEOUT) == 1
    assert "Traceback" not in child.stderr.read()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_server_starts_without_l4_and_stops_when_signalled(tmp_path, process, signum):
    port = free_port()
    path = write_config(tmp_path, "http://127.0.0.1:1/v1", port=port)
    child = process("-m", "agentknow.server", "--config", path)
    log = read_until(child, "Uvicorn running")  # D19
    assert "L4 is not ready" in log
    child.send_signal(signum)
    assert child.wait(TIMEOUT) == 0
    assert "Traceback" not in child.stderr.read()
