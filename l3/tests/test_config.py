from pathlib import Path

import pytest
from pydantic import ValidationError

from agentknow.config import ServerConfig, load_config


def test_defaults():
    config = ServerConfig()
    assert (config.host, config.port, config.storage_url) == (
        "127.0.0.1", 8600, "http://127.0.0.1:8650/v1")
    assert config.embedding.model_dump() == {
        "provider": "ollama", "model": "bge-m3", "dim": 1024, "url": "http://127.0.0.1:11434"}
    assert config.modules.model_dump() == dict.fromkeys(
        ["code", "docs", "db", "memory", "state"], True)
    assert config.repos == config.docs == config.databases == config.allowed_roots == []
    assert config.budget.max_tokens == 4000
    assert config.tool_timeout_seconds == 30


def test_load_config_resolves_paths_against_the_file(tmp_path):
    path = tmp_path / "server.yaml"
    path.write_text(
        "repos: [{name: r, path: src/r}]\n"
        "docs: [{collection: c, path: docs}]\n"
        "allowed_roots: [., /srv/x]\n"
        "databases: [{name: d, type: sqlite, dsn_env: D_DSN}]\n",
        encoding="utf-8")
    config = load_config(path)
    repo = config.repos[0]
    assert (repo.path, repo.languages, repo.branch, repo.editable) == (
        tmp_path / "src/r", ["python"], None, False)
    assert config.docs[0].path == tmp_path / "docs"
    assert config.allowed_roots == [tmp_path, Path("/srv/x")]
    assert config.databases[0].schemas is None


def test_load_config_relative_file_gives_absolute_paths(tmp_path, monkeypatch):
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "server.yaml").write_text(
        "repos: [{name: r, path: r}]\n"
        "docs: [{collection: c, path: docs}]\n"
        "allowed_roots: [.]\n",
        encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    config = load_config(Path("conf/server.yaml"))
    monkeypatch.chdir("/")
    base = tmp_path.resolve() / "conf"
    assert config.repos[0].path == base / "r"
    assert config.docs[0].path == base / "docs"
    assert config.allowed_roots == [base]


def test_load_config_empty_file(tmp_path):
    path = tmp_path / "server.yaml"
    path.write_text("", encoding="utf-8")
    assert load_config(path) == ServerConfig()


def test_unsupported_database_type(tmp_path):
    path = tmp_path / "server.yaml"
    path.write_text("databases: [{name: d, type: mysql, dsn_env: D}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="後續計畫"):
        load_config(path)


@pytest.mark.parametrize("text", [
    "host: 0.0.0.0\n",
    "modules: {cdoe: false}\n",
    "tool_timeout: 3\n",
    "- a list\n",
])
def test_bad_config_refused(tmp_path, text):
    path = tmp_path / "server.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path)


def test_example_config_loads():
    config = load_config(Path(__file__).parents[1] / "server.yaml")
    assert config.port == 8600


def test_core_module_is_always_on():
    assert ServerConfig().modules.enabled("core")
    with pytest.raises(ValidationError):
        ServerConfig(modules={"core": False})


@pytest.mark.parametrize("text", [
    "repos: [{name: a/b, path: .}]\n",
    "repos: [{name: 'a#b', path: .}]\n",
    "repos: [{name: '..', path: .}]\n",
    "repos: [{name: '', path: .}]\n",
    "docs: [{collection: a/b, path: .}]\n",
    "docs: [{collection: '.', path: .}]\n",
    "docs: [{collection: 'x#', path: .}]\n",
])
def test_source_names_must_fit_a_uri(tmp_path, text):
    path = tmp_path / "server.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError, match="name"):
        load_config(path)


@pytest.mark.parametrize("text", [
    "repos: [{name: a, path: .}, {name: a, path: x}]\n",
    "repos: [{name: a, path: .}]\ndocs: [{collection: a, path: .}]\n",
    "docs: [{collection: a, path: .}]\ndatabases: [{name: a, type: sqlite, dsn_env: D}]\n",
])
def test_source_names_are_unique_across_kinds(tmp_path, text):
    path = tmp_path / "server.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError, match="more than one source named 'a'"):
        load_config(path)


def test_a_bad_source_name_is_a_config_error_for_server_and_worker(tmp_path, capsys):
    from agentknow import worker
    from agentknow.server import main as server_main
    path = tmp_path / "server.yaml"
    path.write_text("repos: [{name: a/b, path: .}]\n", encoding="utf-8")
    assert server_main(["--config", str(path)]) == 1
    assert worker.main(["--config", str(path)]) == 1
    assert "repos.0.name" in capsys.readouterr().err
