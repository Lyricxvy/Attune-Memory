"""Embedding providers used by semantic MCP search and explicit index builds."""
from __future__ import annotations

from hashlib import sha256
import json
import math
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import ConfigError, Settings
from .indexes import Vector
from .text import segments


class EmbeddingProvider(Protocol):
    identity: str

    def embed(self, texts: list[str]) -> list[Vector]: ...


class BackendError(RuntimeError):
    """An operational backend failure described by a stable error category."""


class LocalEmbedding:
    identity = "local-hash-v1"

    def embed(self, texts: list[str]) -> list[Vector]:
        result = []
        for text in texts:
            vector = [0.0] * 256
            for token in segments(text):
                bucket = sha256(token.encode()).digest()[0]
                vector[bucket] += 1.0
            result.append(vector)
        return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint_url(value: str, setting: str) -> str:
    try:
        value = value.rstrip("/")
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            raise ValueError
        if parsed.query or parsed.fragment:
            raise ValueError
        parsed.port
    except ValueError:
        raise ConfigError(f"{setting} must be an HTTP(S) URL without credentials, query or fragment") from None
    return value


class HTTPEmbedding:
    def __init__(self, provider: str, model: str, url: str, credential: str, timeout: int) -> None:
        self.provider, self.model, self.url = provider, model, url
        self.identity = f"{provider}:{model}:{url}"
        self.timeout = timeout
        self.headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if credential:
            self.headers["Authorization"] = f"Bearer {credential}"

    def embed(self, texts: list[str]) -> list[Vector]:
        path = "/embeddings" if self.provider == "openai" else "/api/embed"
        request = Request(self.url + path, headers=self.headers,
                          data=json.dumps({"model": self.model, "input": texts}).encode())
        try:
            with build_opener(NoRedirect()).open(request, timeout=self.timeout) as response:
                size_limit = 16 * 1024 * 1024
                raw = response.read(size_limit + 1)
                if len(raw) > size_limit:
                    raise ValueError
                data = json.loads(raw)
            if self.provider == "openai":
                indexed = sorted(data["data"], key=lambda item: item["index"])
                if [item["index"] for item in indexed] != list(range(len(texts))):
                    raise ValueError
                vectors = [item["embedding"] for item in indexed]
            else:
                vectors = data["embeddings"]
            validate_vectors(vectors, len(texts))
            return vectors
        except HTTPError as exc:
            raise BackendError("embedding_auth" if exc.code in (401, 403) else "embedding_http") from None
        except (URLError, TimeoutError, OSError):
            raise BackendError("embedding_connection") from None
        except (ValueError, TypeError, KeyError, OverflowError):
            raise BackendError("embedding_response") from None


def validate_vectors(vectors: list[Vector], count: int, dimension: int | None = None) -> int:
    if len(vectors) != count or not vectors:
        raise ValueError("Unexpected embedding count")
    size = dimension if dimension is not None else len(vectors[0])
    if not 1 <= size <= 16384 or any(len(vector) != size or any(type(n) not in (int, float)
                                      or not math.isfinite(n) for n in vector) for vector in vectors):
        raise ValueError("Invalid embedding dimension or values")
    return size


def embedding_from(settings: Settings) -> EmbeddingProvider | None:
    provider = settings.get("ATTUNE_EMBEDDING_PROVIDER", "off").lower()
    if provider == "off":
        return None
    if provider == "local":
        return LocalEmbedding()
    if provider not in {"ollama", "openai"}:
        raise ConfigError("ATTUNE_EMBEDDING_PROVIDER must be off, local, openai or ollama")
    if provider == "openai":
        base = "https://api.openai.com/v1"
        model = settings.get("ATTUNE_EMBEDDING_MODEL", "text-embedding-3-small")
        key = settings.get("OPENAI_API_KEY")
        if not key:
            raise ConfigError("OPENAI_API_KEY is required when OpenAI embeddings are enabled")
    else:
        base = "http://127.0.0.1:11434"
        model = settings.get("ATTUNE_EMBEDDING_MODEL", "embeddinggemma")
        key = ""
    url = endpoint_url(settings.get("ATTUNE_EMBEDDING_URL", base), "ATTUNE_EMBEDDING_URL")
    return HTTPEmbedding(provider, model, url, key, settings.integer("ATTUNE_BACKEND_TIMEOUT", 10, 1, 120))
