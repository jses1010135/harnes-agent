"""Turning text into vectors (D7)."""

import hashlib
import math
import re
from typing import Protocol

import httpx

from agentknow.app.errors import ToolError
from agentknow.config import ServerConfig

# A CJK character is a word of its own; elsewhere a word is a run of letters and digits.
_WORD = re.compile(r"[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+")
_OLLAMA_TIMEOUT_SECONDS = 30.0  # the first call loads the model


class Embedder(Protocol):
    dim: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """Hashed bag of words, normalised: the same everywhere, for tests."""

    def __init__(self, dim: int):
        self.dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(text) for text in texts]

    def _one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for word in _WORD.findall(text.lower()):
            digest = hashlib.sha256(word.encode("utf-8", "surrogatepass")).digest()
            vector[int.from_bytes(digest[:8], "big") % self.dim] += 1.0
        norm = math.sqrt(sum(x * x for x in vector))
        if not norm:  # no words: still a unit vector
            return [1.0] + [0.0] * (self.dim - 1)
        return [x / norm for x in vector]


class OllamaEmbedder:
    def __init__(self, url: str, model: str, dim: int):
        self.url = url.rstrip("/")
        self.model = model
        self.dim = dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        # A dependency that is down or misconfigured is not an error of ours.
        try:
            return await self._request(texts)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError) as error:
            raise ToolError(
                "SOURCE_UNAVAILABLE", f"embedding failed: {error}",
                "請確認 Ollama 已啟動且 model 為 bge-m3") from error

    async def _request(self, texts: list[str]) -> list[list[float]]:
        # trust_env=False: a proxy from the environment must not come between us and loopback.
        async with httpx.AsyncClient(timeout=_OLLAMA_TIMEOUT_SECONDS, trust_env=False) as http:
            response = await http.post(
                f"{self.url}/api/embed", json={"model": self.model, "input": texts})
        response.raise_for_status()
        vectors = response.json()["embeddings"]
        if len(vectors) != len(texts):
            raise ValueError(f"{self.model} gave {len(vectors)} vectors for {len(texts)} texts")
        wrong = next((len(v) for v in vectors if len(v) != self.dim), None)
        if wrong is not None:
            raise ValueError(f"{self.model} gave vectors of length {wrong}, not {self.dim}")
        return vectors


def make_embedder(cfg: ServerConfig) -> Embedder:
    embedding = cfg.embedding
    if embedding.provider == "hash":
        return HashEmbedder(embedding.dim)
    return OllamaEmbedder(embedding.url, embedding.model, embedding.dim)
