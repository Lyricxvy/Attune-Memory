"""Optional Streamable HTTP transport, using the official MCP SDK."""
import hmac
import ipaddress
from pathlib import Path
from typing import Annotated

from .config import ConfigError, Settings, read_bearer, validate_bearer
from .mcp import event, open_retrieval, search


def serve_http(settings: Settings, database: str, limit: int) -> None:
    try:
        from mcp.server.fastmcp import FastMCP
        from mcp.server.transport_security import TransportSecuritySettings
        from mcp.types import ToolAnnotations
        from pydantic import Field
        from starlette.responses import Response
        import uvicorn
    except ImportError:
        raise ConfigError("Install the 'http' extra to enable Streamable HTTP") from None

    host = settings.get("ATTUNE_HTTP_BIND", "127.0.0.1")
    port = settings.integer("ATTUNE_HTTP_PORT", 8765, 1, 65535)
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        raise ConfigError("ATTUNE_HTTP_BIND must be a literal IPv4 or IPv6 address") from None
    bearer = settings.get("ATTUNE_HTTP_TOKEN")
    token_file = settings.get("ATTUNE_HTTP_TOKEN_FILE")
    if token_file and not bearer:
        bearer = read_bearer(Path(token_file).expanduser())
    if not local or bearer:
        validate_bearer(bearer)
    if database == ":memory:":
        raise ConfigError("Streamable HTTP requires a persistent database path")

    allowed_hosts = {f"localhost:{port}", f"127.0.0.1:{port}", f"[::1]:{port}"}
    allowed_hosts.update(s.strip() for s in settings.get("ATTUNE_HTTP_ALLOWED_HOSTS").split(",") if s.strip())
    allowed_origins = {f"http://{item}" for item in allowed_hosts}
    allowed_origins.update(s.strip() for s in settings.get("ATTUNE_HTTP_ALLOWED_ORIGINS").split(",") if s.strip())
    server = FastMCP("attune-memory", host=host, port=port, stateless_http=True, json_response=True,
                     transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                                  allowed_hosts=sorted(allowed_hosts),
                                                                  allowed_origins=sorted(allowed_origins)))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def memory_search(query: Annotated[str, Field(min_length=1, max_length=4000)],
                      limit: Annotated[int, Field(ge=1, le=20, strict=True)] = limit) -> list[dict]:
        """Find current memories relevant to a query."""
        if not query.strip():
            raise ValueError("Search query is blank")
        try:
            with open_retrieval(settings, database) as retrieval:
                return search(retrieval, query, limit)
        except Exception:
            event("error", "query_failed", category="fact_store")
            raise RuntimeError("Memory search failed") from None

    application = server.streamable_http_app()

    async def app(scope, receive, send):
        if bearer and scope["type"] == "http":
            headers = dict(scope["headers"])
            auth = headers.get(b"authorization", b"")
            if not hmac.compare_digest(auth, f"Bearer {bearer}".encode()):
                event("warning", "auth_rejected", transport="http")
                response = Response("Unauthorized", 401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await application(scope, receive, send)

    with open_retrieval(settings, database):
        pass
    event("info", "startup_complete", transport="http", port=port)
    uvicorn.run(app, host=host, port=port, access_log=False, proxy_headers=False)
