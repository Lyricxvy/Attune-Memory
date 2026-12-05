"""Local stdio MCP adapter for the memory core's search and capabilities."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import sys

from . import __version__
from .config import ConfigError, Settings
from .embeddings import BackendError
from .manager import Memory
from .retrieval import Retrieval, configured_retrieval

PROTOCOL_VERSION = "2025-11-25"
COMPATIBLE_VERSIONS = {PROTOCOL_VERSION, "2025-06-18", "2025-03-26"}
TOOLS = {
    "memory_search": {
        "description": "Find current memories relevant to a query.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 4000},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
}


class Session:
    def __init__(self, retrieval: Retrieval, default_limit: int = 5) -> None:
        self.retrieval = retrieval
        self.default_limit = default_limit
        self.negotiated = False
        self.ready = False

    @staticmethod
    def _error(request_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}

    def handle(self, message) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str):
            return self._error(message.get("id"), -32600, "Invalid Request")
        if "id" not in message:
            if method == "notifications/initialized" and self.negotiated:
                self.ready = True
            return None
        request_id = message["id"]
        params = message.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Expected object parameters")
        if method == "initialize" and not self.negotiated:
            requested = params.get("protocolVersion")
            if not isinstance(requested, str):
                return self._error(request_id, -32602, "Expected protocolVersion")
            self.negotiated = True
            result = {
                "protocolVersion": requested if requested in COMPATIBLE_VERSIONS else PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "attune-memory", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif not self.ready:
            return self._error(request_id, -32002, "Server not initialized")
        elif method == "tools/list":
            result = {"tools": [{"name": name, **spec} for name, spec in TOOLS.items()]}
        elif method == "tools/call":
            if params.get("name") != "memory_search":
                return self._error(request_id, -32602, "Unknown tool")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict) or set(arguments) - {"query", "limit"}:
                return self._error(request_id, -32602, "Invalid search arguments")
            query, limit = arguments.get("query"), arguments.get("limit", self.default_limit)
            if not isinstance(query, str) or not query.strip() or len(query) > 4000:
                return self._error(request_id, -32602, "Invalid search query")
            if type(limit) is not int or not 1 <= limit <= 20:
                return self._error(request_id, -32602, "Invalid search limit")
            try:
                data = search(self.retrieval, query, limit)
                ok = True
            except Exception:
                event("error", "query_failed", category="fact_store")
                data, ok = {"message": "Memory search failed"}, False
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": not ok}
        else:
            return self._error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


_LEVELS = {"debug": 10, "info": 20, "warning": 30, "error": 40}
_min_level = _LEVELS["info"]


def event(level: str, name: str, **fields) -> None:
    if _LEVELS[level] >= _min_level:
        print(json.dumps({"component": "attune-mcp", "level": level, "event": name, **fields}),
              file=sys.stderr, flush=True)


@contextmanager
def open_retrieval(settings: Settings, database: str):
    from contextlib import ExitStack

    with Memory(database) as memory, ExitStack() as stack:
        try:
            service = stack.enter_context(configured_retrieval(settings, memory, database))
        except BackendError:
            event("warning", "backend_degraded", category="index_connection")
            service = Retrieval(memory, None)
        yield service


def search(retrieval: Retrieval, query: str, limit: int) -> list[dict]:
    rows, mode = retrieval.search(query, limit)
    event("info" if mode in {"lexical", "hybrid"} else "warning", "query_complete", mode=mode, matches=len(rows))
    return rows


def serve_stdio(settings: Settings, database: str, limit: int) -> None:
    protocol_output = sys.stdout
    protocol_output.reconfigure(encoding="utf-8")
    sys.stdin.reconfigure(encoding="utf-8")
    # Reserve the original stream for frames even if an optional SDK prints to stdout.
    from contextlib import redirect_stdout

    with redirect_stdout(sys.stderr), open_retrieval(settings, database) as retrieval:
        session = Session(retrieval, limit)
        event("info", "startup_complete", transport="stdio")
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except ValueError:
                response = session._error(None, -32700, "Parse error")
            else:
                ready = session.ready
                response = session.handle(message)
                if session.ready and not ready:
                    event("info", "handshake_complete", transport="stdio")
            if response is not None:
                print(json.dumps(response, ensure_ascii=False), file=protocol_output, flush=True)


def main(argv: list[str] | None = None) -> int:
    global _min_level
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", nargs="?", help="Optional legacy database path")
    args = parser.parse_args(argv)
    try:
        settings = Settings()
        log_level = settings.get("ATTUNE_LOG_LEVEL", "info").lower()
        if log_level not in _LEVELS:
            raise ConfigError("ATTUNE_LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        _min_level = _LEVELS[log_level]
        database = settings.database(args.database, legacy_dsh=True)
        transport = settings.get("ATTUNE_MCP_TRANSPORT", "stdio").lower()
        limit = settings.integer("ATTUNE_SEARCH_LIMIT", 5, 1, 20)
        if transport == "stdio":
            serve_stdio(settings, database, limit)
        elif transport == "http":
            from .mcp_http import serve_http
            serve_http(settings, database, limit)
        else:
            raise ConfigError("ATTUNE_MCP_TRANSPORT must be stdio or http")
    except ConfigError as exc:
        event("error", "startup_failed", category="config", detail=str(exc))
        return 2
    except Exception:
        event("error", "startup_failed", category="storage_or_transport")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
