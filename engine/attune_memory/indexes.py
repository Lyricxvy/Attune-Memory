"""Replaceable vector indexes. The fact database is queried separately."""
from __future__ import annotations

from collections.abc import Sequence
import json
import math
from pathlib import Path
import sqlite3
from typing import Protocol

Vector = list[float]
VectorRows = Sequence[tuple[str, Vector]]


class VectorIndex(Protocol):
    def upsert(self, name: str, rows: VectorRows) -> None: ...
    def search(self, name: str, query: Vector, limit: int) -> list[str]: ...
    def drop(self, name: str) -> None: ...


def cosine(a: Vector, b: Vector) -> float:
    if len(a) != len(b):
        raise ValueError("Vector dimension mismatch")
    scale = math.hypot(*a) * math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / scale if scale else 0.0


class SQLiteIndex:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.conn.execute("CREATE TABLE IF NOT EXISTS vectors ("
                          "name TEXT, id TEXT, embedding TEXT NOT NULL, PRIMARY KEY (name, id))")

    def upsert(self, name: str, rows: VectorRows) -> None:
        self.conn.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?)",
                              ((name, key, json.dumps(vector)) for key, vector in rows))

    def search(self, name: str, query: Vector, limit: int) -> list[str]:
        rows = self.conn.execute("SELECT id, embedding FROM vectors WHERE name=?", (name,))
        scores = [(cosine(query, json.loads(vector)), key) for key, vector in rows]
        return [key for score, key in sorted(scores, key=lambda row: (-row[0], row[1]))[:limit] if score > 0]

    def drop(self, name: str) -> None:
        self.conn.execute("DELETE FROM vectors WHERE name=?", (name,))


class ChromaIndex:
    def __init__(self, url: str, token: str) -> None:
        from chromadb import HttpClient

        self.client = HttpClient(host=url, headers={"Authorization": f"Bearer {token}"} if token else None)

    def upsert(self, name: str, rows: VectorRows) -> None:
        collection = self.client.get_or_create_collection(name, embedding_function=None,
                                                          metadata={"hnsw:space": "cosine"})
        collection.upsert(ids=[key for key, _ in rows], embeddings=[v for _, v in rows])

    def search(self, name: str, query: Vector, limit: int) -> list[str]:
        collection = self.client.get_collection(name, embedding_function=None)
        result = collection.query(query_embeddings=[query], n_results=limit, include=["distances"])
        return [key for key, distance in zip(result["ids"][0], result["distances"][0], strict=True)
                if distance < 1]

    def drop(self, name: str) -> None:
        self.client.delete_collection(name)


class MilvusIndex:
    def __init__(self, url: str, token: str, timeout: int) -> None:
        from pymilvus import MilvusClient

        self.client = MilvusClient(uri=url, token=token, timeout=timeout)
        self.timeout = timeout

    def upsert(self, name: str, rows: VectorRows) -> None:
        if not self.client.has_collection(name, timeout=self.timeout):
            self.client.create_collection(name, dimension=len(rows[0][1]), id_type="string", max_length=64,
                                          metric_type="COSINE", consistency_level="Strong", timeout=self.timeout)
        self.client.upsert(name, [{"id": key, "vector": v} for key, v in rows], timeout=self.timeout)

    def search(self, name: str, query: Vector, limit: int) -> list[str]:
        result = self.client.search(name, data=[query], limit=limit, timeout=self.timeout)[0]
        return [str(hit["id"]) for hit in result if hit["distance"] > 0]

    def drop(self, name: str) -> None:
        self.client.drop_collection(name, timeout=self.timeout)
