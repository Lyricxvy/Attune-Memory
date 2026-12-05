from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from attune_memory import Memory
from attune_memory.bootstrap import initialize_token
from attune_memory.config import ConfigError, Settings
from attune_memory.embeddings import BackendError, embedding_from
from attune_memory.retrieval import configured_retrieval


class RuntimeConfiguration(unittest.TestCase):
    def test_process_environment_and_explicit_database(self):
        with TemporaryDirectory() as root:
            settings = Settings({"LOCALAPPDATA": root, "XDG_CONFIG_HOME": root, "XDG_DATA_HOME": root,
                                 "ATTUNE_DB_PATH": str(Path(root) / "explicit.db")})
            self.assertEqual(settings.database(), str(Path(root) / "explicit.db"))
            self.assertEqual(settings.database(":memory:"), ":memory:")
            self.assertIsNone(embedding_from(settings))

    @unittest.skipUnless(find_spec("dotenv"), "dotenv extra not installed")
    def test_dotenv_precedence_and_defaults(self):
        with TemporaryDirectory() as root:
            conf = Path(root) / ".env"
            conf.write_text("ATTUNE_LOG_LEVEL=WARNING\nATTUNE_SEARCH_LIMIT=8\n", encoding="utf-8")
            settings = Settings({"ATTUNE_ENV_FILE": str(conf), "ATTUNE_LOG_LEVEL": "DEBUG",
                                 "ATTUNE_SEARCH_LIMIT": ""})
            self.assertEqual(settings.get("ATTUNE_LOG_LEVEL"), "DEBUG")
            self.assertEqual(settings.integer("ATTUNE_SEARCH_LIMIT", 5, 1, 20), 8)
            self.assertEqual(settings.get("ATTUNE_EMBEDDING_PROVIDER", "off"), "off")

    def test_missing_openai_key_is_reported_only_when_selected(self):
        with self.assertRaisesRegex(ConfigError, "OPENAI_API_KEY"):
            embedding_from(Settings({"ATTUNE_EMBEDDING_PROVIDER": "openai"}))

    def test_token_file_is_created_once_and_invalid_existing_file_is_rejected(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "bearer"
            initialize_token(path)
            original = path.read_bytes()
            initialize_token(path)
            self.assertEqual(path.read_bytes(), original)
            path.write_bytes(b"")
            with self.assertRaisesRegex(ConfigError, "HTTP authentication"):
                initialize_token(path)

    def test_bootstrap_persists_database_and_stdio_keeps_logs_off_stdout(self):
        with TemporaryDirectory() as root:
            database = Path(root) / "memory" / "memory.db"
            with Memory(str(database)) as memory:
                memory.add("用户偏好光谱实验报告包含校准清单", "profile", "preference", explicit=True)
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith("ATTUNE_") and key != "DSH_ATTUNE_MEMORY_DB"}
            env.update(LOCALAPPDATA=root, XDG_CONFIG_HOME=root, XDG_DATA_HOME=root, DSH_HOME=root)
            startup = [sys.executable, "-X", "utf8", "-B", "-m"]
            for _ in range(2):
                subprocess.run([*startup, "attune_memory.bootstrap"], env=env, capture_output=True, check=True)
            self.assertFalse((Path(root) / "attune-memory" / "memory.db").exists())
            calls = [
                {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/call", "params": {"name": "memory_search",
                                                           "arguments": {"query": "光谱实验报告"}}},
            ]
            result = subprocess.run([*startup, "attune_memory.mcp"], env=env, check=True,
                input="\n".join(json.dumps({"jsonrpc": "2.0", **call}) for call in calls),
                capture_output=True, encoding="utf-8", timeout=15)
            frames = [json.loads(line) for line in result.stdout.splitlines()]
            events = [json.loads(line) for line in result.stderr.splitlines()]
            self.assertEqual([frame["id"] for frame in frames], [1, 2])
            self.assertIn("校准清单", result.stdout)
            self.assertNotIn("光谱", result.stderr)
            self.assertEqual([log["event"] for log in events],
                             ["startup_complete", "handshake_complete", "query_complete"])


class OptionalIndex(unittest.TestCase):
    def test_default_path_stays_offline(self):
        with Memory(":memory:") as memory, configured_retrieval(Settings({}), memory, ":memory:") as reader:
            with patch("socket.create_connection", side_effect=AssertionError("unexpected network request")):
                self.assertEqual(reader.search("光谱样品", 5), ([], "lexical"))

    def test_index_rebuild_invalidation_and_fallback(self):
        with TemporaryDirectory() as root:
            database = str(Path(root) / "facts.db")
            settings = Settings({"ATTUNE_EMBEDDING_PROVIDER": "local"})
            with Memory(database) as memory:
                row = memory.add("用户偏好光谱实验报告包含校准清单", "profile", "preference", explicit=True)["memory"]
                memory.add("实验室内部资料包含特殊光谱清单", "domain", "fact", explicit=True,
                           injection_policy="never")
                with configured_retrieval(settings, memory, database) as index:
                    self.assertEqual(index.build(), (1, True))
                    generation = index._current()
                    with patch.object(index.embedder, "embed", side_effect=BackendError("embedding_connection")):
                        with self.assertRaises(BackendError):
                            index.build()
                        self.assertEqual(index._current(), generation)
                        self.assertEqual(index.search("光谱实验", 5)[1], "embedding_connection")
                    self.assertEqual(index.search("光谱实验", 5)[1], "hybrid")
                    memory.forget(row["id"])
            with Memory(database) as memory, configured_retrieval(settings, memory, database) as index:
                with patch.object(index.index, "search", return_value=["forged", *[
                    entry[0] for entry in index.state.execute("SELECT id FROM index_members")
                ]]):
                    self.assertEqual(index.search("光谱实验", 5)[0], [])
                    memory.restore(row["id"])
                    self.assertEqual(len(index.search("光谱实验", 5)[0]), 1)
                    memory.update(row["id"], content="用户偏好质谱报告包含样本质量说明")
                    self.assertEqual(index.search("光谱实验", 5)[0], [])
                self.assertEqual(index.build(), (1, True))
                self.assertNotEqual(index._current(), generation)
            with closing(sqlite3.connect(database + ".vectors.sqlite")) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM index_members").fetchone()[0], 1)


class ProviderContract(unittest.TestCase):
    def test_openai_and_ollama_requests_against_local_endpoint(self):
        observed = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                observed.append((self.path, "Authorization" in self.headers, len(body["input"])))
                if body["model"] == "unavailable":
                    self.send_error(503)
                    return
                vectors = [[1.0, 0.0], [0.0, 1.0]]
                result = ({"data": [{"index": i, "embedding": vectors[i]} for i in (1, 0)]}
                          if self.path.startswith("/v1/") else {"embeddings": vectors})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as endpoint:
            listener = Thread(target=endpoint.serve_forever, daemon=True)
            listener.start()
            base = f"http://127.0.0.1:{endpoint.server_port}"
            try:
                for provider, path in (("openai", "/v1"), ("ollama", "")):
                    config = {"ATTUNE_EMBEDDING_PROVIDER": provider, "ATTUNE_EMBEDDING_URL": base + path,
                              "OPENAI_API_KEY": "fixture"}
                    model = embedding_from(Settings(config))
                    self.assertEqual(model.embed(["sample one", "sample two"]), [[1.0, 0.0], [0.0, 1.0]])
                broken = embedding_from(Settings(config | {"ATTUNE_EMBEDDING_MODEL": "unavailable"}))
                with self.assertRaisesRegex(BackendError, "embedding_http"):
                    broken.embed(["sample one"])
                self.assertEqual(observed, [('/v1/embeddings', True, 2), ('/api/embed', False, 2),
                                            ('/api/embed', False, 1)])
            finally:
                endpoint.shutdown()
                listener.join()


@unittest.skipUnless(find_spec("mcp"), "HTTP extra not installed")
class HttpTransport(unittest.TestCase):
    def test_loopback_auth_host_origin_and_tool(self):
        with TemporaryDirectory() as root:
            database = str(Path(root) / "memory.db")
            with Memory(database) as memory:
                memory.add("用户偏好光谱报告写明校准过程", "profile", "preference", explicit=True)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            fixture_bearer = secrets.token_urlsafe(32)
            env = dict(os.environ, ATTUNE_DB_PATH=database, ATTUNE_MCP_TRANSPORT="http", ATTUNE_HTTP_PORT=str(port),
                       ATTUNE_HTTP_BIND="127.0.0.1", ATTUNE_EMBEDDING_PROVIDER="off",
                       ATTUNE_LOG_LEVEL="INFO", LOCALAPPDATA=root, XDG_CONFIG_HOME=root, XDG_DATA_HOME=root)
            env["ATTUNE_HTTP_TOKEN"] = fixture_bearer
            env.pop("ATTUNE_ENV_FILE", None)
            command = [sys.executable, "-X", "utf8", "-B", "-m", "attune_memory.mcp"]
            with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
                try:
                    def post(method, params=None, *, signed=True, **headers):
                        headers.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                                        "MCP-Protocol-Version": "2025-11-25"})
                        if signed:
                            headers["Authorization"] = "Bearer " + fixture_bearer
                        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
                        url = f"http://127.0.0.1:{port}/mcp"
                        try:
                            with urlopen(Request(url, json.dumps(message).encode(), headers), timeout=3) as reply:
                                return reply.status, json.load(reply)
                        except HTTPError as exc:
                            return exc.code, None

                    deadline = time.monotonic() + 12
                    while True:
                        try:
                            self.assertEqual(post("tools/list", signed=False)[0], 401)
                            break
                        except URLError:
                            if server.poll() is not None or time.monotonic() >= deadline:
                                self.fail("MCP HTTP server did not start")
                            time.sleep(0.1)
                    self.assertEqual(post("tools/list", Host="other.invalid")[0], 421)
                    self.assertEqual(post("tools/list", Origin="https://other.invalid")[0], 403)
                    status, response = post("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                                            "clientInfo": {"name": "test", "version": "1"}})
                    self.assertEqual(status, 200)
                    self.assertIn("tools", response["result"]["capabilities"])
                    status, reply = post("tools/call", {"name": "memory_search", "arguments": {"query": "光谱报告"}})
                    self.assertEqual(status, 200)
                    self.assertIn("校准过程", json.dumps(reply, ensure_ascii=False))
                finally:
                    server.terminate()
                    _, logs = server.communicate(timeout=8)
            self.assertNotIn(fixture_bearer.encode(), logs)
            self.assertNotIn("光谱报告".encode(), logs)


if __name__ == "__main__":
    unittest.main()
