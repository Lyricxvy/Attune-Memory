"""Opt-in semantic candidates with SQLite as the authoritative fact store."""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import sqlite3
from typing import Protocol
from uuid import uuid4

from .config import ConfigError, Settings
from .embeddings import BackendError, EmbeddingProvider, embedding_from, endpoint_url, validate_vectors
from .indexes import ChromaIndex, MilvusIndex, SQLiteIndex, VectorIndex
from .search import is_expired
from .util import now_iso, parse_iso


class BaseMemoryDB(Protocol):
    user_id: str

    def search(self, query: str | None = None, **kwargs) -> list[dict]: ...
    def list(self, *, limit: int = 50, offset: int = 0) -> list[dict]: ...
    def get(self, memory_id: str) -> dict | None: ...


def public_fact(row: dict, user: str, now: str) -> bool:
    return (row["user_id"] == user and row["status"] == "active" and row["scope"] == "global"
            and row["injection_policy"] != "never" and row.get("invalidation") is None
            and (not row.get("valid_from") or parse_iso(row["valid_from"]) <= parse_iso(now))
            and not is_expired(row, now))


def version_of(row: dict) -> str:
    return sha256(row["content"].encode()).hexdigest()


@dataclass
class Retrieval:
    facts: BaseMemoryDB
    embedder: EmbeddingProvider | None
    index: VectorIndex | None = None
    state: sqlite3.Connection | None = None
    fingerprint: str = ""

    def _current(self) -> tuple[str, int] | None:
        assert self.state is not None
        return self.state.execute("SELECT name, dimension FROM active_indexes WHERE fingerprint=?",
                                  (self.fingerprint,)).fetchone()

    def build(self) -> tuple[int, bool]:
        """Stage a complete collection before publishing its ID in the local index database."""
        if self.embedder is None:
            raise ConfigError("Enable ATTUNE_EMBEDDING_PROVIDER before rebuilding an index")
        assert self.state is not None and self.index is not None
        timestamp = now_iso()
        name = "attune_" + uuid4().hex
        count = 0
        dimension = None
        self.state.execute("BEGIN IMMEDIATE")
        try:
            previous = self._current()
            for offset in range(0, 50001, 32):
                page = self.facts.list(limit=32, offset=offset)
                if not page:
                    break
                if offset + len(page) > 50000:
                    raise ConfigError("Index build supports up to 50000 active facts")
                facts = [row for row in page if public_fact(row, self.facts.user_id, timestamp)]
                if not facts:
                    continue
                vectors = self.embedder.embed([row["content"] for row in facts])
                dimension = validate_vectors(vectors, len(facts), dimension)
                keys = [sha256((name + row["id"]).encode()).hexdigest() for row in facts]
                self.index.upsert(name, list(zip(keys, vectors, strict=True)))
                self.state.executemany("INSERT INTO index_members VALUES (?, ?, ?, ?)",
                    ((name, key, row["id"], version_of(row)) for key, row in zip(keys, facts, strict=True)))
                count += len(facts)
            self.state.execute("INSERT OR REPLACE INTO active_indexes VALUES (?, ?, ?)",
                               (self.fingerprint, name, dimension or 0))
            self.state.commit()
        except BaseException:
            self.state.rollback()
            try:
                self.index.drop(name)
            except Exception:
                pass
            raise
        cleanup_ok = True
        if previous and previous[1]:
            try:
                self.index.drop(previous[0])
            except Exception:
                cleanup_ok = False
            else:
                self.state.execute("DELETE FROM index_members WHERE name=?", (previous[0],))
        return count, cleanup_ok

    def search(self, query: str, limit: int) -> tuple[list[dict], str]:
        lexical = self.facts.search(query, limit=limit, policies=("always", "contextual", "on_demand"))
        if self.embedder is None:
            return lexical, "lexical"
        assert self.state is not None and self.index is not None
        current = self._current()
        if not current or current[1] == 0:
            return lexical, "index_missing"
        name, dimension = current
        try:
            query_vectors = self.embedder.embed([query])
            validate_vectors(query_vectors, 1, dimension)
            keys = self.index.search(name, query_vectors[0], min(4 * limit, 80))
            selected = {row["id"]: row for row in lexical}
            scores = dict.fromkeys(selected, 0.0)
            for rank, key in enumerate(selected, 1):
                scores[key] = 1 / (60 + rank)
            timestamp = now_iso()
            for rank, key in enumerate(dict.fromkeys(keys), 1):
                entry = self.state.execute("SELECT fact_id, version FROM index_members WHERE name=? AND id=?",
                                           (name, key)).fetchone()
                if entry is None:
                    continue
                fact_id, version = entry
                fact = self.facts.get(fact_id)
                if fact is None or not public_fact(fact, self.facts.user_id, timestamp) or version_of(fact) != version:
                    continue
                if fact_id not in selected:
                    selected[fact_id] = {field: fact[field] for field in
                                         ("id", "content", "type", "subtype", "status", "scope", "injection_policy")}
                scores[fact_id] = scores.get(fact_id, 0.0) + 1 / (60 + rank)
            ordered = sorted(selected, key=lambda fact_id: (-scores[fact_id], fact_id))[:limit]
            return [selected[fact_id] for fact_id in ordered], "hybrid"
        except BackendError as exc:
            return lexical, str(exc)
        except (ValueError, TypeError):
            return lexical, "index_dimension_or_response"
        except Exception:
            return lexical, "index_connection"


@contextmanager
def configured_retrieval(settings: Settings, facts: BaseMemoryDB, database: str):
    embedder = embedding_from(settings)
    backend = settings.get("ATTUNE_VECTOR_STORE", "sqlite").lower()
    if backend not in {"sqlite", "chroma", "milvus"}:
        raise ConfigError("ATTUNE_VECTOR_STORE must be sqlite, chroma or milvus")
    if embedder is None:
        yield Retrieval(facts, None)
        return
    state_path = ":memory:" if database == ":memory:" else str(Path(database).with_suffix(Path(database).suffix + ".vectors.sqlite"))
    url = ""
    if backend != "sqlite":
        port = 8000 if backend == "chroma" else 19530
        url = endpoint_url(settings.get("ATTUNE_VECTOR_URL", f"http://127.0.0.1:{port}"), "ATTUNE_VECTOR_URL")
    fingerprint = sha256(f"v1\n{facts.user_id}\n{backend}\n{url}\n{embedder.identity}".encode()).hexdigest()
    with closing(sqlite3.connect(state_path, isolation_level=None, timeout=5)) as state:
        state.execute("PRAGMA journal_mode=WAL")
        state.execute("CREATE TABLE IF NOT EXISTS active_indexes (fingerprint TEXT PRIMARY KEY, name TEXT, dimension INTEGER)")
        state.execute("CREATE TABLE IF NOT EXISTS index_members (name TEXT, id TEXT, fact_id TEXT, version TEXT, PRIMARY KEY (name, id))")
        try:
            index = {"sqlite": lambda: SQLiteIndex(state),
                     "chroma": lambda: ChromaIndex(url, settings.get("ATTUNE_VECTOR_TOKEN")),
                     "milvus": lambda: MilvusIndex(url, settings.get("ATTUNE_VECTOR_TOKEN"),
                                                   settings.integer("ATTUNE_BACKEND_TIMEOUT", 10, 1, 120))}[backend]()
        except ImportError:
            raise ConfigError(f"Install the '{backend}' extra to use the {backend} index") from None
        except ConfigError:
            raise
        except Exception as exc:
            raise BackendError("index_connection") from exc
        yield Retrieval(facts, embedder, index, state, fingerprint)
