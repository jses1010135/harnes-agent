import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from agentknow.app.errors import ToolError
from agentknow.config import ServerConfig
from agentknow.core.embed import HashEmbedder, OllamaEmbedder, make_embedder


async def test_hash_embedder_deterministic_and_normalized():
    e = HashEmbedder(4)
    [a] = await e.embed(["請假 流程"])
    [b] = await e.embed(["請假 流程"])
    assert a == b and abs(sum(x * x for x in a) - 1) < 1e-6


async def test_hash_embedder_is_a_bag_of_words():
    e = HashEmbedder(64)
    a, b, c, empty = await e.embed(["load config", "Config, load!", "delete user", ""])
    assert a == b != c
    assert abs(sum(x * x for x in empty) - 1) < 1e-6  # never a zero vector


@pytest.fixture
def ollama():
    """A stand-in for Ollama's /api/embed: vectors of length 3.

    A model named in `broken` gets that (status, body) instead.
    """
    seen = []
    broken = {
        "http-500": (500, b'{"error": "boom"}'),
        "http-404": (404, b'{"error": "model not found"}'),
        "not-json": (200, b"<html>"),
        "no-key": (200, b"{}"),
        "not-object": (200, b"[]"),
        "not-vectors": (200, b'{"embeddings": [1]}'),
        "too-few": (200, b'{"embeddings": []}'),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body))
            data = json.dumps({"embeddings": [[1.0, 0.0, 0.0]] * len(body["input"])}).encode()
            status, data = broken.get(body["model"], (200, data))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()
    thread.join(10)


async def test_ollama_embedder(ollama):
    url, seen = ollama
    vectors = await OllamaEmbedder(url, "bge-m3", 3).embed(["a", "b"])
    assert vectors == [[1.0, 0.0, 0.0]] * 2
    assert seen == [("/api/embed", {"model": "bge-m3", "input": ["a", "b"]})]


def assert_unavailable(error):
    assert error.code == "SOURCE_UNAVAILABLE"
    assert error.hint == "請確認 Ollama 已啟動且 model 為 bge-m3"


@pytest.mark.parametrize("model", [
    "http-500", "http-404", "not-json", "no-key", "not-object", "not-vectors", "too-few"])
async def test_ollama_embedder_bad_answer(ollama, model):
    url, _ = ollama
    with pytest.raises(ToolError) as e:
        await OllamaEmbedder(url, model, 3).embed(["a"])
    assert_unavailable(e.value)


async def test_ollama_embedder_wrong_dim(ollama):
    url, _ = ollama
    with pytest.raises(ToolError) as e:
        await OllamaEmbedder(url, "bge-m3", 4).embed(["a"])
    assert_unavailable(e.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:1", "http://[broken", "no-scheme"])
async def test_ollama_embedder_unreachable(url):
    with pytest.raises(ToolError) as e:
        await OllamaEmbedder(url, "bge-m3", 3).embed(["a"])
    assert_unavailable(e.value)


async def test_ollama_embedder_nothing_to_embed():
    assert await OllamaEmbedder("http://127.0.0.1:1", "bge-m3", 3).embed([]) == []


def test_make_embedder():
    hashed = make_embedder(ServerConfig(embedding={"provider": "hash", "dim": 4}))
    default = make_embedder(ServerConfig())
    assert isinstance(hashed, HashEmbedder) and hashed.dim == 4
    assert isinstance(default, OllamaEmbedder) and default.dim == 1024
