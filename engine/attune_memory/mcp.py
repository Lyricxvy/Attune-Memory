"""Local stdio MCP adapter for the memory core's search and capabilities."""
from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .manager import Memory
from .rpc import handle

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
    def __init__(self, memory: Memory) -> None:
        self.memory = memory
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
            query, limit = arguments.get("query"), arguments.get("limit", 5)
            if not isinstance(query, str) or not query.strip() or len(query) > 4000:
                return self._error(request_id, -32602, "Invalid search query")
            if type(limit) is not int or not 1 <= limit <= 20:
                return self._error(request_id, -32602, "Invalid search limit")
            response = handle(self.memory, {"id": request_id, "op": "search",
                                            "args": {"query": query, "limit": limit}})
            data = response["result"] if response["ok"] else {"message": "Memory search failed"}
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": not response["ok"]}
        else:
            return self._error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", help="SQLite path or :memory: for a temporary session")
    args = parser.parse_args()
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    with Memory(args.database) as memory:
        session = Session(memory)
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except ValueError:
                response = session._error(None, -32700, "Parse error")
            else:
                response = session.handle(message)
            if response is not None:
                print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
