"""Tests for mcps.json's standard `type` field and the Streamable HTTP
transport (MCP spec 2025-03-26+), using httpx.MockTransport as the server."""
import json
import os

import httpx
import pytest

from mcp.client import (
    MCPClientSession,
    MCPConfig,
    MCPManager,
    MCPServerConfig,
    generate_mcps_schema,
)

URL = "http://localhost:9000/mcp"
TOOLS = [{"name": "echo", "description": "Echoes text", "inputSchema": {"type": "object"}}]


def test_transport_resolution():
    assert MCPServerConfig(command="npx").transport == "stdio"
    assert MCPServerConfig(type="stdio", command="npx").transport == "stdio"
    assert MCPServerConfig(url=URL).transport == "auto"
    assert MCPServerConfig(type="http", url=URL).transport == "http"
    assert MCPServerConfig(type="streamable-http", url=URL).transport == "http"
    assert MCPServerConfig(type="sse", url=URL).transport == "sse"
    assert MCPServerConfig().transport == ""


def test_unknown_keys_from_other_clients_are_ignored():
    cfg = MCPServerConfig.model_validate({"type": "stdio", "command": "x", "disabled": False, "alwaysAllow": []})
    assert cfg.command == "x"


def _rpc_result(msg, result):
    return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


class FakeHTTPServer:
    """Minimal Streamable HTTP MCP server. Answers tools/call over an SSE
    stream (with an unrelated server notification first) and everything
    else as a plain JSON body."""

    def __init__(self, session_id="sess-123"):
        self.session_id = session_id
        self.requests = []
        self.deleted = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "DELETE":
            self.deleted = request.headers.get("mcp-session-id") == self.session_id
            return httpx.Response(200)

        msg = json.loads(request.content)
        method = msg.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                json=_rpc_result(msg, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                                       "serverInfo": {"name": "fake"}}),
                headers={"Mcp-Session-Id": self.session_id},
            )
        if request.headers.get("mcp-session-id") != self.session_id:
            return httpx.Response(400, text="missing session")
        if "id" not in msg:
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json=_rpc_result(msg, {"tools": TOOLS}))
        if method == "tools/call":
            text = msg["params"]["arguments"]["text"]
            body = (
                'event: message\ndata: {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}\n\n'
                "event: message\n"
                f"data: {json.dumps(_rpc_result(msg, {'content': [{'type': 'text', 'text': text}]}))}\n\n"
            )
            return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                         "error": {"code": -32601, "message": "nope"}})


@pytest.mark.asyncio
async def test_streamable_http_session(mock_engine):
    """A pre-2026 server: server/discover is rejected (no session), so the
    client falls back to the initialize handshake with a session id."""
    server = FakeHTTPServer()
    session = MCPClientSession("remote", MCPServerConfig(type="http", url=URL, headers={"Authorization": "Bearer t"}),
                               config_mgr=mock_engine.config_mgr)
    session._http_client = httpx.AsyncClient(transport=httpx.MockTransport(server))

    assert await session.connect() is True, session.error_message
    assert session.transport_type == "http"
    assert [t["name"] for t in session.tools] == ["echo"]

    assert json.loads(server.requests[0].content)["method"] == "server/discover"
    init_req = server.requests[1]
    assert json.loads(init_req.content)["params"]["protocolVersion"] == "2025-06-18"
    assert "text/event-stream" in init_req.headers["accept"]
    assert init_req.headers["authorization"] == "Bearer t"
    assert session.protocol_version == "2025-06-18"
    # After initialize, every request carries the session id and the negotiated version.
    for req in server.requests[2:]:
        assert req.headers["mcp-session-id"] == "sess-123"
        assert req.headers["mcp-protocol-version"] == "2025-06-18"

    assert await session.call_tool("echo", {"text": "hi"}) == "hi"

    with pytest.raises(RuntimeError, match="nope"):
        await session._send_request("unknown/method", {})

    await session.close()
    assert server.deleted is True
    assert session.is_connected is False


@pytest.mark.asyncio
async def test_untyped_url_falls_back_to_sse(mock_engine):
    """A url with no type tries Streamable HTTP first; a 4xx on that POST
    means a legacy HTTP+SSE server, so the client retries over SSE."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/sse":
            return httpx.Response(405)
        if request.method == "GET" and request.url.path == "/sse":
            return httpx.Response(200, text="event: endpoint\ndata: /messages\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        if request.method == "POST" and request.url.path == "/messages":
            msg = json.loads(request.content)
            if "id" not in msg:
                return httpx.Response(202)
            result = {"tools": TOOLS} if msg["method"] == "tools/list" else {"protocolVersion": "2024-11-05"}
            return httpx.Response(200, json=_rpc_result(msg, result))
        return httpx.Response(404)

    session = MCPClientSession("legacy", MCPServerConfig(url="http://localhost:9000/sse"),
                               config_mgr=mock_engine.config_mgr)
    session._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    assert await session.connect() is True, session.error_message
    assert session.transport_type == "sse"
    assert session.error_message is None
    assert calls[0] == ("POST", "/sse")
    assert ("GET", "/sse") in calls
    await session.close()


@pytest.mark.asyncio
async def test_explicit_http_does_not_fall_back(mock_engine):
    session = MCPClientSession("remote", MCPServerConfig(type="http", url=URL), config_mgr=mock_engine.config_mgr)
    session._http_client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(405)))
    assert await session.connect() is False
    assert session.transport_type == "http"
    assert "405" in session.error_message


@pytest.mark.asyncio
async def test_missing_required_field(mock_engine):
    session = MCPClientSession("bad", MCPServerConfig(type="stdio"), config_mgr=mock_engine.config_mgr)
    assert await session.connect() is False
    assert "requires 'command'" in session.error_message

    session = MCPClientSession("bad", MCPServerConfig(type="http"), config_mgr=mock_engine.config_mgr)
    assert await session.connect() is False
    assert "requires 'url'" in session.error_message


@pytest.mark.asyncio
async def test_invalid_entry_does_not_block_others(mock_engine, temp_workspace):
    mcps_file = os.path.join(temp_workspace, "mcps.json")
    with open(mcps_file, "w", encoding="utf-8") as f:
        json.dump({
            "$schema": "./mcps.schema.json",
            "mcpServers": {
                "bad": {"type": "websocket", "url": "ws://x"},
                "good": {"type": "stdio", "command": "x"},
            },
        }, f)

    manager = MCPManager(filepath=mcps_file, config_mgr=mock_engine.config_mgr)
    config = manager.load_config()
    assert config.schema_url == "./mcps.schema.json"
    assert list(config.mcpServers) == ["good"]
    assert "type" in manager.config_errors["bad"]
    # The schema file is created next to mcps.json when missing.
    assert os.path.exists(os.path.join(temp_workspace, "mcps.schema.json"))


def test_schema_matches_shipped_file():
    schema = generate_mcps_schema(os.devnull)
    server = schema["$defs"]["MCPServerConfig"]
    type_enum = server["properties"]["type"]["anyOf"][0]["enum"]
    assert type_enum == ["stdio", "http", "streamable-http", "sse"]
    assert "$schema" in schema["properties"]

    shipped = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "mcps.schema.json")
    with open(shipped, encoding="utf-8") as f:
        assert json.load(f) == schema, "mcps.schema.json is stale: regenerate with mcp.client.generate_mcps_schema()"


def test_mcp_config_round_trips_schema_alias():
    cfg = MCPConfig.model_validate({"$schema": "./mcps.schema.json", "mcpServers": {}})
    assert cfg.model_dump(by_alias=True, exclude_none=True)["$schema"] == "./mcps.schema.json"
