from pathlib import Path

import pytest
from pydantic import ValidationError

from agentloop.config import L2Config, load_config

L2_YAML = Path(__file__).parent.parent / "l2.yaml"


def _write(tmp_path, text):
    p = tmp_path / "l2.yaml"
    p.write_text(text)
    return p


def test_config_defaults(tmp_path):
    c = load_config(_write(tmp_path, "{}"))
    assert (c.listen.port, c.llm.model, c.limits.steps, c.max_concurrent_runs) == (8700, "claude-opus-5-6", 50, 4)
    assert c.mcp_servers["l3"].approval_required_tools == ["code_edit"]


def test_shipped_yaml_is_the_defaults():
    assert load_config(L2_YAML) == L2Config()


def test_empty_file_is_the_defaults(tmp_path):
    assert load_config(_write(tmp_path, "")) == L2Config()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "example.com"])
def test_config_rejects_non_loopback(tmp_path, host):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, f'listen: {{host: "{host}"}}'))


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_config_accepts_loopback(tmp_path, host):
    assert load_config(_write(tmp_path, f'listen: {{host: "{host}"}}')).listen.host == host


def test_config_rejects_unknown_key(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, "limits: {step: 3}"))


def test_partial_l3_entry_keeps_the_l3_defaults(tmp_path):
    c = load_config(_write(tmp_path, "mcp_servers: {l3: {url: http://127.0.0.1:9999/mcp}}"))
    l3 = c.mcp_servers["l3"]
    assert l3.url == "http://127.0.0.1:9999/mcp" and l3.trusted is True
    assert l3.hidden_tools == ["memory_write", "memory_list", "state_*"]
    assert l3.approval_required_tools == ["code_edit"]


def test_l3_entry_fields_override_the_defaults(tmp_path):
    c = load_config(_write(tmp_path, "mcp_servers: {l3: {trusted: false, hidden_tools: []}}"))
    l3 = c.mcp_servers["l3"]
    assert (l3.url, l3.trusted, l3.hidden_tools) == ("http://127.0.0.1:8600/mcp", False, [])


def test_other_servers_start_from_the_plain_defaults(tmp_path):
    c = load_config(_write(tmp_path, "mcp_servers: {x: {url: http://127.0.0.1:1/mcp}}"))
    x = c.mcp_servers["x"]
    assert (x.trusted, x.hidden_tools, x.approval_required_tools) == (False, [], [])


@pytest.mark.parametrize("name", ["a__b", "l3__"])
def test_a_server_name_cannot_hold_the_tool_name_separator(name):
    with pytest.raises(ValidationError, match="__"):
        L2Config.model_validate({"mcp_servers": {name: {"url": "http://127.0.0.1:1/mcp"}}})


def test_the_server_name_l2_is_reserved(tmp_path):
    """L2's own tools are named l2__…"""
    path = tmp_path / "l2.yaml"
    path.write_text("mcp_servers: {l2: {url: http://127.0.0.1:1/mcp}}")
    with pytest.raises(ValueError, match="l2"):
        load_config(path)
