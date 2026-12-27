from pathlib import Path

import pytest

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


def test_config_rejects_non_loopback(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, "listen: {host: 0.0.0.0}"))


def test_config_rejects_unknown_key(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, "limits: {step: 3}"))
