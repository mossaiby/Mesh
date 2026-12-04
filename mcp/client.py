import asyncio
import atexit
import base64
import json
import os
import sys
import shutil
import subprocess
import urllib.parse
from typing import Dict, List, Any, Literal, Optional, Union
import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tools.base import BaseTool
from tools.registry import ToolRegistry
from mcp.skills import (
    SKILLS_EXTENSION,
    LocalSkill,
    MCPSkill,
    MCPSkillTool,
    catalog_prompt,
    decode_resource_contents,
    discover_local_skills,
    parse_skill_entry,
    verify_skill_file,
)
from version import __version__
from config import default_timeout, APP_ROOT

# Global registry of active MCP sessions for automatic cleanup on process termination
_ACTIVE_MCP_SESSIONS: List["MCPClientSession"] = []


def _cleanup_all_mcp_sessions():
    """Cleanly terminates all background stdio MCP server processes and closes connections on exit."""
    global _ACTIVE_MCP_SESSIONS
    for session in list(_ACTIVE_MCP_SESSIONS):
        if session.process and session.process.returncode is None:
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(session.process.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                else:
                    session.process.terminate()
            except Exception:
                pass


atexit.register(_cleanup_all_mcp_sessions)


MCP_TRANSPORT_TYPES = ("stdio", "http", "streamable-http", "sse")

# Current ("modern") protocol revision: stateless, no initialize handshake;
# every request carries its version, client info and capabilities in _meta.
MODERN_PROTOCOL_VERSION = "2026-07-28"
# Revisions requested from older servers through the legacy initialize
# handshake: Streamable HTTP needs 2025-03-26+, stdio/SSE use 2024-11-05.
HTTP_PROTOCOL_VERSION = "2025-06-18"
LEGACY_PROTOCOL_VERSION = "2024-11-05"

_META_PREFIX = "io.modelcontextprotocol/"
# JSON-RPC errors only modern servers send; seeing one means the server
# speaks 2026-07-28+ and must not be sent an initialize handshake.
ERR_HEADER_MISMATCH = -32020
ERR_MISSING_CLIENT_CAPABILITY = -32021
ERR_UNSUPPORTED_PROTOCOL_VERSION = -32022
_MODERN_ERROR_CODES = {ERR_HEADER_MISMATCH, ERR_MISSING_CLIENT_CAPABILITY, ERR_UNSUPPORTED_PROTOCOL_VERSION}
# How long to wait for a stdio server to answer server/discover before
# assuming an older server that ignores unknown methods.
STDIO_DISCOVER_TIMEOUT = 10.0
# Requests whose Mcp-Name header carries a param (Streamable HTTP, 2026-07-28).
_MCP_NAME_PARAM = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


class MCPError(RuntimeError):
    """A JSON-RPC error returned by an MCP server."""
    def __init__(self, message: str, code: Optional[int] = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data

    @classmethod
    def from_rpc(cls, err: Any) -> "MCPError":
        if isinstance(err, dict):
            return cls(str(err.get("message") or "MCP Error"), err.get("code"), err.get("data"))
        return cls(str(err))

    @property
    def supported_versions(self) -> List[str]:
        supported = self.data.get("supported") if isinstance(self.data, dict) else None
        return [v for v in supported if isinstance(v, str)] if isinstance(supported, list) else []


class MCPConfiguredSkill(BaseModel):
    """A skill written by the user for one MCP server (mcps.json
    `mcpServers.<name>.skills.<skill>`). Same fields as a skills.json entry."""
    enabled: bool = Field(default=True, description="Whether the skill starts enabled; /skills toggles it for the session.")
    description: str = Field(default="No description", description="One-line summary shown in /skills and /mcps.")
    system_instruction: Optional[str] = Field(
        default=None,
        description="Instructions added to the system prompt while this server is connected and enabled."
    )


class MCPServerConfig(BaseModel):
    """One entry of mcps.json's `mcpServers`, in the de facto format shared
    by Claude Code, Claude Desktop, Cursor, VS Code (.mcp.json) and others.
    Unknown keys other clients use are ignored rather than rejected; Mesh's
    own `skills` key is likewise ignored by other clients."""
    model_config = ConfigDict(json_schema_extra={
        "anyOf": [{"required": ["command"]}, {"required": ["url"]}],
        "allOf": [
            {
                "if": {"properties": {"type": {"const": "stdio"}}, "required": ["type"]},
                "then": {"required": ["command"]}
            },
            {
                "if": {"properties": {"type": {"enum": ["http", "streamable-http", "sse"]}}, "required": ["type"]},
                "then": {"required": ["url"]}
            }
        ]
    })

    type: Optional[Literal["stdio", "http", "streamable-http", "sse"]] = Field(
        default=None,
        description="Transport: 'stdio' (local subprocess), 'http' (Streamable HTTP; 'streamable-http' is an alias) "
                    "or 'sse' (legacy HTTP+SSE). If omitted: 'stdio' when 'command' is set; when only 'url' is set, "
                    "Streamable HTTP is tried first with a fallback to SSE."
    )
    command: Optional[str] = Field(default=None, description="stdio: executable to launch.")
    args: List[str] = Field(default_factory=list, description="stdio: command-line arguments.")
    env: Optional[Dict[str, str]] = Field(default=None, description="stdio: extra environment variables for the server process.")
    url: Optional[str] = Field(default=None, description="http/sse: server endpoint URL.")
    headers: Optional[Dict[str, str]] = Field(default=None, description="http/sse: extra HTTP headers, e.g. Authorization.")
    skills: Union[List[str], Dict[str, MCPConfiguredSkill]] = Field(
        default_factory=dict,
        description="Mesh extension (other MCP clients ignore it): skills for this server's tools, used only while the "
                    "server is connected and enabled. Either a list of paths (relative to mcps.json) to Agent Skill "
                    "folders: a SKILL.md, a directory holding one, or a folder of such directories; only names and "
                    "descriptions go into the system prompt and the model loads a skill when it needs it. Or an "
                    "object of inline skills keyed by name, whose instructions are always in the system prompt."
    )

    @property
    def transport(self) -> str:
        """Effective transport: 'stdio', 'http', 'sse', 'auto' (url without
        a type: HTTP, falling back to SSE), or '' when neither command nor
        url is set."""
        if self.type == "streamable-http":
            return "http"
        if self.type:
            return self.type
        if self.command:
            return "stdio"
        if self.url:
            return "auto"
        return ""


class MCPConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_url: Optional[str] = Field(
        default=None,
        alias="$schema",
        description="JSON Schema URI for IDE validation and autocompletion in mcps.json."
    )
    mcpServers: Dict[str, MCPServerConfig] = Field(default_factory=dict, description="MCP servers, keyed by name.")


class _HTTPStatusError(MCPError):
    """An HTTP error status from a Streamable HTTP POST. When the body was a
    JSON-RPC error, its code and data are kept (modern servers answer e.g.
    an unsupported version with HTTP 400 and error -32022)."""
    def __init__(self, status_code: int, message: str, rpc_error: Optional[Dict[str, Any]] = None):
        super().__init__(message,
                         rpc_error.get("code") if rpc_error else None,
                         rpc_error.get("data") if rpc_error else None)
        self.status_code = status_code
        self.rpc_error = rpc_error


def _header_value(value: str) -> str:
    """Encodes an Mcp-* header value; non-ASCII, control characters or
    surrounding whitespace use the spec's =?base64?...?= form."""
    if value.isascii() and value.isprintable() and value == value.strip() \
            and not (value.startswith("=?") and value.endswith("?=")):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def generate_mcps_schema(filepath: Optional[str] = None) -> Dict[str, Any]:
    """Generates a JSON Schema (Draft 2020-12) for mcps.json and saves it to
    filepath (default: mcps.schema.json next to the app)."""
    schema = MCPConfig.model_json_schema(by_alias=True)
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "Mesh MCP Servers Schema"
    schema["description"] = "JSON Schema for Mesh's mcps.json (the common 'mcpServers' format)."
    if filepath is None:
        filepath = os.path.join(APP_ROOT, "mcps.schema.json")
    try:
        with open(filepath, "w", encoding="utf-8", newline="\n") as f:
            json.dump(schema, f, indent=2)
            f.write("\n")
    except Exception:
        pass
    return schema


class MCPToolAdapter(BaseTool):
    """Adapts a remote MCP tool into Mesh's local BaseTool interface."""
    def __init__(self, server_name: str, name: str, description: str, parameters: Dict[str, Any], session):
        self.server_name = server_name
        self.name = name
        self.description = description or f"MCP tool from server '{server_name}'"
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.session = session
        self.is_proxied = True  # Remote MCP tools route through SubAgentDistiller
        self.requires_guard = True  # MCP servers are third-party code with unpredictable side effects

    async def execute(self, **kwargs) -> Any:
        return await self.session.call_tool(self.name, kwargs)


class MCPClientSession:
    """Manages an MCP server connection (stdio subprocess, Streamable HTTP,
    or legacy HTTP+SSE) and its JSON-RPC messaging."""
    def __init__(self, name: str, config: MCPServerConfig, config_mgr: Optional[Any] = None):
        self.name = name
        self.config = config
        self._config_mgr = config_mgr
        self.process: Optional[asyncio.subprocess.Process] = None
        transport = config.transport
        self.transport_type: str = "http" if transport == "auto" else (transport or "stdio")
        self._http_client: Optional[httpx.AsyncClient] = None
        # Legacy Streamable HTTP only: session id assigned at initialize.
        self._mcp_session_id: Optional[str] = None
        # Protocol revision in use. MODERN_PROTOCOL_VERSION means the
        # stateless 2026-07-28 protocol (_meta on every request).
        self._protocol_version: Optional[str] = None
        self.server_capabilities: Dict[str, Any] = {}
        self.server_info: Dict[str, Any] = {}
        self.instructions: Optional[str] = None
        # Skills extension (io.modelcontextprotocol/skills).
        self.skills: List[MCPSkill] = []
        self.skills_supported = False
        self.skills_directory_read = False
        self.skills_error: Optional[str] = None
        self._post_url: Optional[str] = None
        self._endpoint_event: asyncio.Event = asyncio.Event()
        self._request_id = 0
        self._pending_requests: Dict[int, asyncio.Future] = {}
        self.tools: List[Dict[str, Any]] = []
        self.is_connected = False
        self.error_message: Optional[str] = None
        self.stderr_log: List[str] = []
        self._reader_task: Optional[asyncio.Task] = None
        self._stderr_task: Optional[asyncio.Task] = None
        self._sse_task: Optional[asyncio.Task] = None

    async def connect(self) -> bool:
        transport = self.config.transport

        if transport == "stdio":
            if not self.config.command:
                self.error_message = "Transport 'stdio' requires 'command' in server configuration."
                return False
            self.transport_type = "stdio"
            return await self._connect_stdio()

        if transport in ("http", "sse", "auto") and not self.config.url:
            self.error_message = f"Transport '{self.config.type}' requires 'url' in server configuration."
            return False

        if transport == "sse":
            self.transport_type = "sse"
            return await self._connect_sse()

        if transport == "http":
            self.transport_type = "http"
            return await self._connect_http()

        if transport == "auto":
            # No 'type' given: per the MCP spec's backwards-compatibility
            # guidance, try Streamable HTTP first and fall back to the
            # legacy HTTP+SSE transport if the server rejects the POST.
            self.transport_type = "http"
            if await self._connect_http(fallback_on_4xx=True):
                return True
            if self.transport_type != "sse":
                return False
            self.error_message = None
            return await self._connect_sse()

        self.error_message = "MCP server configuration must provide either 'command' (stdio) or 'url' (http/sse)."
        return False

    @property
    def protocol_version(self) -> Optional[str]:
        return self._protocol_version

    @property
    def is_modern(self) -> bool:
        return self._protocol_version == MODERN_PROTOCOL_VERSION

    def _mcp_timeout(self) -> float:
        return self._config_mgr.config.timeouts.mcp if self._config_mgr else default_timeout("mcp")

    def _request_meta(self) -> Dict[str, Any]:
        return {
            _META_PREFIX + "protocolVersion": MODERN_PROTOCOL_VERSION,
            _META_PREFIX + "clientInfo": {"name": "Mesh", "version": __version__},
            _META_PREFIX + "clientCapabilities": {},
        }

    # ---- Handshake: 2026-07-28 server/discover, with a legacy fallback ----

    async def _handshake(self, legacy_version: str, timeout: float, discover_timeout: float) -> None:
        """Works out which protocol era the server speaks, following the
        2026-07-28 versioning rules: probe with server/discover; a discover
        result or a modern-only error (-32020..-32022) means a modern server,
        while any other error or no answer means an older server, which gets
        the initialize handshake instead."""
        legacy_choice = legacy_version
        try:
            if await self._discover(discover_timeout):
                return
        except MCPError as e:
            if e.code == ERR_UNSUPPORTED_PROTOCOL_VERSION:
                # A modern server that doesn't speak our revision; use an
                # older revision it lists, through initialize.
                older = sorted(v for v in e.supported_versions if v < MODERN_PROTOCOL_VERSION)
                if not older:
                    raise MCPError(f"Server supports protocol versions {e.supported_versions}, "
                                   f"none of which Mesh speaks.", e.code, e.data)
                legacy_choice = older[-1]
            elif e.code in _MODERN_ERROR_CODES:
                raise
            # Anything else (method not found, invalid params, HTTP 4xx...)
            # is an older server.
        except asyncio.TimeoutError:
            pass
        self._protocol_version = None

        try:
            await self._legacy_initialize(legacy_choice, timeout)
        except MCPError as e:
            # A modern server that was too slow to answer discover rejects
            # initialize with -32022; switch to the modern protocol.
            if e.code == ERR_UNSUPPORTED_PROTOCOL_VERSION and MODERN_PROTOCOL_VERSION in e.supported_versions:
                if await self._discover(timeout):
                    return
            raise

    async def _discover(self, timeout: float) -> bool:
        """Sends server/discover. Returns True when the server speaks
        MODERN_PROTOCOL_VERSION (the session is then set up for it)."""
        self._protocol_version = MODERN_PROTOCOL_VERSION
        try:
            result = await self._send_request("server/discover", {}, timeout=timeout)
        except BaseException:
            self._protocol_version = None
            raise
        supported = result.get("supportedVersions") or []
        if MODERN_PROTOCOL_VERSION not in supported:
            self._protocol_version = None
            raise MCPError("Unsupported protocol version", ERR_UNSUPPORTED_PROTOCOL_VERSION,
                           {"supported": supported})
        self.server_capabilities = result.get("capabilities") or {}
        meta = result.get("_meta") or {}
        self.server_info = meta.get(_META_PREFIX + "serverInfo") or result.get("serverInfo") or {}
        self.instructions = result.get("instructions")
        return True

    async def _legacy_initialize(self, version: str, timeout: float) -> None:
        init_res = await self._send_request("initialize", {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "Mesh", "version": __version__}
        }, timeout=timeout)
        self.server_capabilities = init_res.get("capabilities") or {}
        self.server_info = init_res.get("serverInfo") or {}
        self.instructions = init_res.get("instructions")
        # Over HTTP this is sent as MCP-Protocol-Version from now on.
        self._protocol_version = init_res.get("protocolVersion") or version
        await self._send_notification("notifications/initialized", {})

    async def _list_all(self, method: str, key: str, timeout: float, params: Optional[Dict[str, Any]] = None) -> List[Any]:
        """Collects every page of a paginated list method."""
        items: List[Any] = []
        cursor = None
        for _ in range(100):
            page_params = dict(params or {})
            if cursor:
                page_params["cursor"] = cursor
            res = await self._send_request(method, page_params, timeout=timeout)
            items.extend(res.get(key) or [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return items

    async def _load_server_lists(self, timeout: float) -> None:
        """After the handshake: fetch tools, and skills when the server
        declares the skills extension."""
        self.tools = await self._list_all("tools/list", "tools", timeout)

        self.skills, self.skills_error = [], None
        ext = (self.server_capabilities.get("extensions") or {}).get(SKILLS_EXTENSION)
        self.skills_supported = isinstance(ext, dict)
        if not self.skills_supported:
            return
        self.skills_directory_read = bool(ext.get("directoryRead"))
        try:
            entries = await self._list_all("skills/list", "skills", timeout)
        except Exception as e:
            self.skills_error = f"skills/list failed: {e}"
            return
        problems = []
        for entry in entries:
            try:
                self.skills.append(parse_skill_entry(self.name, entry))
            except ValueError as e:
                problems.append(str(e))
        if problems:
            self.skills_error = f"Ignored {len(problems)} malformed skill(s): " + "; ".join(problems[:3])

    async def read_resource(self, uri: str) -> Dict[str, Any]:
        return await self._send_request("resources/read", {"uri": uri}, timeout=self._mcp_timeout())

    async def read_skill_file(self, skill: MCPSkill, uri: str):
        """Reads one file of a skill this server listed, after checking it
        belongs to the skill's manifest, and verifies size, digest and (for
        SKILL.md) frontmatter. Returns (str or bytes, mimeType, is_text)."""
        if skill.server != self.name or skill not in self.skills:
            raise ValueError(f"Skill '{skill.qualified_name}' was not listed by MCP server '{self.name}'.")
        if not skill.is_dynamic and skill.manifest_entry(uri) is None:
            files = ", ".join(skill.relative_files()) or "none"
            raise ValueError(f"'{uri}' is not part of skill '{skill.qualified_name}'. Its files: {files}")
        data, mime, is_text = decode_resource_contents(await self.read_resource(uri), uri)
        verify_skill_file(skill, uri, data)
        if not is_text and (mime.startswith("text/") or mime in ("application/json", "application/yaml")):
            is_text = True
        if is_text:
            return data.decode("utf-8", errors="replace"), mime, True
        return data, mime, False

    def _http_headers(self, message: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.config.headers:
            headers.update(self.config.headers)
        if self._mcp_session_id:
            headers["Mcp-Session-Id"] = self._mcp_session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        if self.is_modern and message and message.get("method"):
            method = message["method"]
            headers["Mcp-Method"] = method
            name_param = _MCP_NAME_PARAM.get(method)
            value = (message.get("params") or {}).get(name_param) if name_param else None
            if isinstance(value, str):
                headers["Mcp-Name"] = _header_value(value)
        return headers

    def _ensure_http_client(self, timeout: float) -> httpx.AsyncClient:
        if not self._http_client or getattr(self._http_client, "is_closed", False):
            self._http_client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
        return self._http_client

    async def _connect_http(self, fallback_on_4xx: bool = False) -> bool:
        """Streamable HTTP: every client message is a POST to the single
        endpoint; the reply is either a JSON body or an SSE stream."""
        mcp_timeout = self._mcp_timeout()
        self._mcp_session_id = None
        self._protocol_version = None
        _ACTIVE_MCP_SESSIONS.append(self)

        try:
            await self._handshake(HTTP_PROTOCOL_VERSION, mcp_timeout, discover_timeout=mcp_timeout)
            await self._load_server_lists(mcp_timeout)
            self.is_connected = True
            return True

        except _HTTPStatusError as e:
            if fallback_on_4xx and 400 <= e.status_code < 500 and e.code not in _MODERN_ERROR_CODES:
                # Old HTTP+SSE server: the caller retries over SSE.
                self.transport_type = "sse"
                if self in _ACTIVE_MCP_SESSIONS:
                    _ACTIVE_MCP_SESSIONS.remove(self)
                return False
            self.error_message = f"MCP HTTP initialization failed: {e}"
            await self.close()
            return False
        except Exception as e:
            self.error_message = f"MCP HTTP initialization failed: {e or type(e).__name__}"
            await self.close()
            return False

    async def _http_exchange(self, message: Dict[str, Any], timeout: float) -> Optional[Dict[str, Any]]:
        """POSTs one JSON-RPC message over Streamable HTTP. For a request,
        returns the JSON-RPC response with the matching id; for a
        notification, returns None once the server accepts it."""
        client = self._ensure_http_client(timeout)
        req_id = message.get("id")

        async with client.stream("POST", self.config.url, json=message,
                                 headers=self._http_headers(message), timeout=timeout) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace").strip()
                if resp.status_code == 404 and self._mcp_session_id:
                    raise _HTTPStatusError(404, "MCP session expired (HTTP 404); reconnect the server.")
                rpc = self._match_response(body, req_id) if req_id is not None else None
                if rpc is None:
                    try:
                        parsed = json.loads(body)
                        rpc = parsed if isinstance(parsed, dict) and "error" in parsed else None
                    except (json.JSONDecodeError, ValueError):
                        rpc = None
                err = rpc.get("error") if rpc else None
                if isinstance(err, dict):
                    raise _HTTPStatusError(resp.status_code,
                                           f"HTTP {resp.status_code}: {err.get('message', 'MCP Error')}", err)
                raise _HTTPStatusError(resp.status_code, f"HTTP {resp.status_code}: {body[:300]}")

            session_id = resp.headers.get("mcp-session-id")
            if session_id and not self._mcp_session_id and not self.is_modern:
                self._mcp_session_id = session_id

            if req_id is None:
                return None

            content_type = resp.headers.get("content-type", "").lower()
            if "text/event-stream" in content_type:
                data_lines: List[str] = []
                async for line in resp.aiter_lines():
                    line = line.rstrip("\r\n")
                    if line.startswith("data:"):
                        c = line[5:]
                        data_lines.append(c[1:] if c.startswith(" ") else c)
                        continue
                    if line or not data_lines:
                        continue
                    data_str, data_lines = "\n".join(data_lines), []
                    found = self._match_response(data_str, req_id)
                    if found is not None:
                        return found
                if data_lines:
                    found = self._match_response("\n".join(data_lines), req_id)
                    if found is not None:
                        return found
                raise RuntimeError("MCP HTTP stream ended without a response.")

            found = self._match_response((await resp.aread()).decode("utf-8", errors="replace"), req_id)
            if found is None:
                raise RuntimeError("MCP HTTP response did not contain a JSON-RPC result.")
            return found

    @staticmethod
    def _match_response(data_str: str, req_id: Any) -> Optional[Dict[str, Any]]:
        """Finds the JSON-RPC response for req_id in a JSON payload (a single
        message or a batch). Server-initiated requests/notifications sharing
        the stream are skipped."""
        try:
            payload = json.loads(data_str)
        except (json.JSONDecodeError, ValueError):
            return None
        for msg in payload if isinstance(payload, list) else [payload]:
            if isinstance(msg, dict) and msg.get("id") == req_id and ("result" in msg or "error" in msg):
                return msg
        return None

    async def _connect_stdio(self) -> bool:
        proc_env = os.environ.copy()
        if self.config.env:
            proc_env.update(self.config.env)

        cmd = self.config.command
        args = list(self.config.args)

        if sys.platform == "win32":
            resolved = shutil.which(cmd)
            if resolved:
                cmd = resolved
            if cmd.lower().endswith((".cmd", ".bat")) or not resolved:
                args = ["/c", self.config.command] + args
                cmd = "cmd.exe"

        try:
            self.process = await asyncio.create_subprocess_exec(
                cmd,
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env
            )
            _ACTIVE_MCP_SESSIONS.append(self)
        except Exception as e:
            self.error_message = f"Failed to launch command '{self.config.command}': {str(e)}"
            return False

        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())

        mcp_timeout = self._mcp_timeout()

        try:
            await self._handshake(LEGACY_PROTOCOL_VERSION, mcp_timeout,
                                  discover_timeout=min(mcp_timeout, STDIO_DISCOVER_TIMEOUT))
            await self._load_server_lists(mcp_timeout / 2.0)
            self.is_connected = True
            return True

        except Exception as e:
            stderr_summary = "\n".join(self.stderr_log[-5:]) if self.stderr_log else ""
            err_detail = f": {stderr_summary}" if stderr_summary else f": {str(e)}"
            self.error_message = f"MCP initialization failed{err_detail}"
            await self.close()
            return False

    async def _connect_sse(self) -> bool:
        if not self.config.url:
            self.error_message = "SSE transport requires 'url' in server configuration."
            return False

        _ACTIVE_MCP_SESSIONS.append(self)

        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        if self.config.headers:
            headers.update(self.config.headers)

        self._endpoint_event.clear()
        self._post_url = None

        mcp_timeout = self._config_mgr.config.timeouts.mcp if self._config_mgr else default_timeout("mcp")
        stream_timeout = httpx.Timeout(connect=mcp_timeout, read=None, write=mcp_timeout, pool=mcp_timeout)

        if not self._http_client or getattr(self._http_client, "is_closed", False):
            self._http_client = httpx.AsyncClient(timeout=stream_timeout, follow_redirects=True)

        self._sse_task = asyncio.create_task(self._sse_reader_loop(headers))

        try:
            # Wait for the initial 'endpoint' SSE event
            try:
                await asyncio.wait_for(self._endpoint_event.wait(), timeout=mcp_timeout / 2.0)
            except asyncio.TimeoutError:
                if not self.error_message:
                    self.error_message = f"Timed out waiting for initial SSE 'endpoint' event from {self.config.url}"
                await self.close()
                return False

            if not self._post_url:
                if not self.error_message:
                    self.error_message = f"Failed to establish SSE endpoint for {self.config.url}"
                await self.close()
                return False

            # The deprecated HTTP+SSE transport only exists for servers
            # older than 2026-07-28, so it always uses initialize.
            await self._legacy_initialize(LEGACY_PROTOCOL_VERSION, mcp_timeout)
            await self._load_server_lists(mcp_timeout / 2.0)
            self.is_connected = True
            return True

        except Exception as e:
            if not self.error_message:
                self.error_message = f"MCP SSE initialization failed: {str(e)}"
            await self.close()
            return False

    async def _sse_reader_loop(self, headers: Dict[str, str]):
        mcp_timeout = self._config_mgr.config.timeouts.mcp if self._config_mgr else default_timeout("mcp")
        stream_timeout = httpx.Timeout(connect=mcp_timeout, read=None, write=mcp_timeout, pool=mcp_timeout)

        try:
            if not self._http_client or getattr(self._http_client, "is_closed", False):
                self._http_client = httpx.AsyncClient(timeout=stream_timeout, follow_redirects=True)

            async with self._http_client.stream("GET", self.config.url, headers=headers) as response:
                if response.status_code >= 400:
                    self.error_message = f"SSE connection failed with HTTP {response.status_code}: {response.reason_phrase}"
                    self._endpoint_event.set()
                    return

                event_type = "message"
                data_lines = []

                async for line in response.aiter_lines():
                    line = line.rstrip("\r\n")
                    if not line:
                        if data_lines:
                            data_str = "\n".join(data_lines)
                            await self._handle_sse_event(event_type, data_str)
                        event_type = "message"
                        data_lines = []
                    elif line.startswith(":"):
                        # SSE keep-alive ping or comment
                        continue
                    elif line.startswith("event:"):
                        c = line[6:]
                        if c.startswith(" "):
                            c = c[1:]
                        event_type = c.strip()
                    elif line.startswith("data:"):
                        c = line[5:]
                        if c.startswith(" "):
                            c = c[1:]
                        data_lines.append(c)

                if data_lines:
                    data_str = "\n".join(data_lines)
                    await self._handle_sse_event(event_type, data_str)

        except asyncio.CancelledError:
            pass
        except Exception as e:
            if not self.error_message:
                self.error_message = f"SSE stream error: {str(e)}"
        finally:
            if not self._endpoint_event.is_set():
                self._endpoint_event.set()

    async def _handle_sse_event(self, event_type: str, data_str: str):
        if event_type == "endpoint":
            endpoint_uri = data_str.strip()
            if endpoint_uri.startswith("{"):
                try:
                    parsed = json.loads(endpoint_uri)
                    if isinstance(parsed, dict):
                        endpoint_uri = parsed.get("url", parsed.get("uri", endpoint_uri))
                except Exception:
                    pass
            self._post_url = urllib.parse.urljoin(self.config.url, endpoint_uri)
            self._endpoint_event.set()
            return

        if not data_str.strip():
            return

        try:
            msg = json.loads(data_str)
        except json.JSONDecodeError:
            return

        if isinstance(msg, dict):
            if "id" in msg and msg["id"] in self._pending_requests:
                req_id = msg["id"]
                fut = self._pending_requests.pop(req_id)
                if not fut.done():
                    if "error" in msg and msg["error"] is not None:
                        fut.set_exception(MCPError.from_rpc(msg["error"]))
                    else:
                        fut.set_result(msg.get("result", {}))

    async def _send_request(self, method: str, params: Dict[str, Any], timeout: float = default_timeout("mcp")) -> Dict[str, Any]:
        return self._check_result(method, await self._send_request_raw(method, params, timeout))

    @staticmethod
    def _check_result(method: str, result: Any) -> Dict[str, Any]:
        """Applies 2026-07-28 result rules: a missing resultType means
        "complete" (older servers); "input_required" (multi-round-trip
        requests for sampling/elicitation) isn't supported by Mesh."""
        if not isinstance(result, dict):
            return {}
        result_type = result.get("resultType", "complete")
        if result_type == "complete":
            return result
        if result_type == "input_required":
            raise MCPError(f"MCP server asked for client input to complete '{method}' "
                           f"(sampling/elicitation), which Mesh does not support.")
        raise MCPError(f"MCP server returned an invalid resultType {result_type!r} for '{method}'.")

    async def _send_request_raw(self, method: str, params: Dict[str, Any], timeout: float) -> Any:
        self._request_id += 1
        req_id = self._request_id

        if self.is_modern:
            params = dict(params)
            params["_meta"] = {**(params.get("_meta") or {}), **self._request_meta()}

        req = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params
        }

        if self.transport_type == "http":
            if not self.config.url:
                raise RuntimeError(f"Cannot send request: no URL configured for server '{self.name}'.")
            resp = await asyncio.wait_for(self._http_exchange(req, timeout), timeout=timeout)
            if resp.get("error") is not None:
                raise MCPError.from_rpc(resp["error"])
            return resp.get("result", {})

        fut = asyncio.get_running_loop().create_future()
        self._pending_requests[req_id] = fut

        if self.transport_type == "stdio":
            if not self.process or self.process.stdin is None:
                self._pending_requests.pop(req_id, None)
                raise RuntimeError("Server process stdin is unavailable.")

            data = json.dumps(req) + "\n"
            self.process.stdin.write(data.encode('utf-8'))
            await self.process.stdin.drain()

        elif self.transport_type == "sse":
            if not self._post_url:
                self._pending_requests.pop(req_id, None)
                raise RuntimeError(f"Cannot send request: SSE post endpoint is not initialized for server '{self.name}'.")

            post_headers = {"Content-Type": "application/json"}
            if self.config.headers:
                post_headers.update(self.config.headers)

            if not self._http_client or getattr(self._http_client, "is_closed", False):
                self._http_client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)

            try:
                resp = await self._http_client.post(
                    self._post_url,
                    json=req,
                    headers=post_headers,
                    timeout=timeout
                )
                if resp.status_code >= 400:
                    self._pending_requests.pop(req_id, None)
                    raise RuntimeError(f"HTTP POST to MCP endpoint failed with status {resp.status_code}: {resp.text}")

                resp_text = resp.text.strip() if hasattr(resp, "text") else ""
                if resp_text and (resp_text.startswith("{") and resp_text.endswith("}")):
                    try:
                        resp_json = json.loads(resp_text)
                        if isinstance(resp_json, dict) and resp_json.get("id") == req_id:
                            if req_id in self._pending_requests:
                                self._pending_requests.pop(req_id)
                                if "error" in resp_json and resp_json["error"] is not None:
                                    raise MCPError.from_rpc(resp_json["error"])
                                return resp_json.get("result", {})
                    except json.JSONDecodeError:
                        pass
            except Exception as e:
                self._pending_requests.pop(req_id, None)
                raise

        return await asyncio.wait_for(fut, timeout=timeout)

    async def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        req = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params
        }

        if self.transport_type == "stdio":
            if not self.process or self.process.stdin is None:
                return
            data = json.dumps(req) + "\n"
            self.process.stdin.write(data.encode('utf-8'))
            await self.process.stdin.drain()

        elif self.transport_type == "http":
            if not self.config.url:
                return
            try:
                await self._http_exchange(req, timeout=10.0)
            except Exception:
                pass

        elif self.transport_type == "sse":
            if not self._post_url:
                return
            post_headers = {"Content-Type": "application/json"}
            if self.config.headers:
                post_headers.update(self.config.headers)

            if not self._http_client or getattr(self._http_client, "is_closed", False):
                self._http_client = httpx.AsyncClient(timeout=10.0, follow_redirects=True)

            try:
                await self._http_client.post(
                    self._post_url,
                    json=req,
                    headers=post_headers,
                    timeout=10.0
                )
            except Exception:
                pass

    async def _read_loop(self):
        try:
            while self.process and self.process.stdout:
                line = await self.process.stdout.readline()
                if not line:
                    break
                line_str = line.decode('utf-8', errors='replace').strip()
                if not line_str or not (line_str.startswith("{") and line_str.endswith("}")):
                    continue

                try:
                    msg = json.loads(line_str)
                    if "id" in msg and msg["id"] in self._pending_requests:
                        req_id = msg["id"]
                        fut = self._pending_requests.pop(req_id)
                        if not fut.done():
                            if "error" in msg and msg["error"] is not None:
                                fut.set_exception(MCPError.from_rpc(msg["error"]))
                            else:
                                fut.set_result(msg.get("result", {}))
                except json.JSONDecodeError:
                    pass
        except Exception:
            pass

    async def _read_stderr_loop(self):
        try:
            while self.process and self.process.stderr:
                line = await self.process.stderr.readline()
                if not line:
                    break
                line_str = line.decode('utf-8', errors='replace').strip()
                if line_str:
                    self.stderr_log.append(line_str)
                    if len(self.stderr_log) > 50:
                        self.stderr_log.pop(0)
        except Exception:
            pass

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Any:
        mcp_timeout = self._config_mgr.config.timeouts.mcp if self._config_mgr else default_timeout("mcp")
        res = await self._send_request("tools/call", {
            "name": name,
            "arguments": arguments
        }, timeout=mcp_timeout)

        if isinstance(res, dict) and "content" in res:
            text_parts = [item.get("text", "") for item in res["content"] if isinstance(item, dict) and item.get("type") == "text"]
            if text_parts:
                return "\n".join(text_parts)
        return res

    async def close(self):
        self.is_connected = False

        if self in _ACTIVE_MCP_SESSIONS:
            _ACTIVE_MCP_SESSIONS.remove(self)

        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        if self._stderr_task and not self._stderr_task.done():
            self._stderr_task.cancel()
        if self._sse_task and not self._sse_task.done():
            self._sse_task.cancel()

        for req_id, fut in list(self._pending_requests.items()):
            if not fut.done():
                fut.cancel()
        self._pending_requests.clear()

        if self.transport_type == "http" and self._mcp_session_id and self._http_client \
                and not getattr(self._http_client, "is_closed", False):
            # Streamable HTTP: tell the server to end the session. Servers
            # that don't allow this answer 405, which is fine to ignore.
            try:
                await self._http_client.delete(self.config.url, headers=self._http_headers(), timeout=2.0)
            except Exception:
                pass
        self._mcp_session_id = None

        if self._http_client and not getattr(self._http_client, "is_closed", False):
            try:
                await self._http_client.aclose()
            except Exception:
                pass

        if self.process:
            try:
                if self.process.stdin:
                    self.process.stdin.close()
            except Exception:
                pass

            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.process.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL
                    )
                else:
                    self.process.terminate()

                await asyncio.wait_for(self.process.wait(), timeout=2.0)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass

        # Let the cancelled reader tasks actually finish, so none is still
        # pending (and holding a pipe) when the event loop shuts down.
        pending = [t for t in (self._reader_task, self._stderr_task, self._sse_task) if t]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


class MCPManager:
    """Manages parsing of mcps.json, server sessions, tool aggregation, and state toggles."""
    def __init__(self, filepath: Optional[str] = None, config_mgr: Optional[Any] = None):
        if filepath is None:
            self.filepath = os.path.join(APP_ROOT, "mcps.json")
        elif not os.path.isabs(filepath):
            self.filepath = os.path.join(APP_ROOT, filepath)
        else:
            self.filepath = filepath
        self._config_mgr = config_mgr
        self.sessions: Dict[str, MCPClientSession] = {}
        self.adapters: Dict[str, List[MCPToolAdapter]] = {}
        self.enabled_servers: Dict[str, bool] = {}
        self.global_enabled: bool = True
        # Server entries in mcps.json that failed validation, name -> reason.
        self.config_errors: Dict[str, str] = {}
        # Skills extension: ids ('server:skill-path') the user switched off
        # with /skills disable, and the tool that loads skills on demand.
        self.disabled_skills: set = set()
        self.skill_tool = MCPSkillTool(self)
        # Skills written in mcps.json ('skills' key of a server entry):
        # id ('server:name') -> enabled, overriding the file for this session.
        self.configured_skill_state: Dict[str, bool] = {}
        # Skill folders listed in mcps.json ('skills' as a list of paths),
        # per server, and the problems found while scanning them.
        self.local_skills: Dict[str, List[LocalSkill]] = {}
        self.local_skill_errors: Dict[str, str] = {}

    # ---- Skills written for a server in mcps.json ----

    def load_local_skills(self, server: str) -> None:
        """Scans the skill folders a server's entry lists in mcps.json."""
        self.local_skills.pop(server, None)
        self.local_skill_errors.pop(server, None)
        session = self.sessions.get(server)
        if session is None or not isinstance(session.config.skills, list):
            return
        base_dir = os.path.dirname(self.filepath) or APP_ROOT
        skills, problems = discover_local_skills(server, session.config.skills, base_dir)
        self.local_skills[server] = skills
        if problems:
            self.local_skill_errors[server] = "Skill folders: " + "; ".join(problems)

    def _local_skills_of(self, session: "MCPClientSession") -> List[LocalSkill]:
        """A server's local skills, minus any whose id the server itself
        already uses for a skill it offers (those are never replaced)."""
        served = {s.qualified_name for s in session.skills}
        return [s for s in self.local_skills.get(session.name, []) if s.qualified_name not in served]

    def configured_skills(self) -> List[Dict[str, Any]]:
        """Every inline skill configured in mcps.json, as {id, server, name,
        description, system_instruction, enabled}."""
        result = []
        for server, session in self.sessions.items():
            if not isinstance(session.config.skills, dict):
                continue
            for name, cfg in session.config.skills.items():
                skill_id = f"{server}:{name}"
                result.append({
                    "id": skill_id, "server": server, "name": name,
                    "description": cfg.description,
                    "system_instruction": cfg.system_instruction,
                    "enabled": self.configured_skill_state.get(skill_id, cfg.enabled),
                })
        return result

    def active_configured_skills(self) -> List[Dict[str, Any]]:
        """Configured skills whose server is connected and enabled."""
        return [s for s in self.configured_skills()
                if s["enabled"] and self.global_enabled and self.enabled_servers.get(s["server"], True)
                and self.sessions[s["server"]].is_connected]

    # ---- Skills offered by servers (io.modelcontextprotocol/skills) ----

    def all_skills(self) -> List[Union[MCPSkill, LocalSkill]]:
        """Skills loaded on demand: those connected servers offer, and those
        in skill folders mcps.json lists for them."""
        return [s for session in self.sessions.values() if session.is_connected
                for s in self._local_skills_of(session) + session.skills]

    def active_skills(self) -> List[MCPSkill]:
        """Skills of connected, enabled servers that the user hasn't disabled."""
        return [s for s in self.all_skills()
                if self.global_enabled and self.enabled_servers.get(s.server, True)
                and s.qualified_name not in self.disabled_skills]

    def find_skill(self, skill_id: str) -> Optional[MCPSkill]:
        """Looks up an active skill by its id ('server:skill-path'). A bare
        skill name is accepted only when exactly one server offers it, so
        same-named skills never silently stand in for each other."""
        active = self.active_skills()
        match = next((s for s in active if s.qualified_name == skill_id), None)
        if match:
            return match
        by_name = [s for s in active if s.name == skill_id or s.skill_path == skill_id]
        return by_name[0] if len(by_name) == 1 else None

    def set_skill_state(self, skill_id: str, enabled: bool, tool_registry: ToolRegistry) -> bool:
        """Toggles an MCP skill for this session: one a server offers, one
        configured in mcps.json, or both when they share the id."""
        found = False
        if any(s["id"] == skill_id for s in self.configured_skills()):
            self.configured_skill_state[skill_id] = enabled
            found = True
        if any(s.qualified_name == skill_id for s in self.all_skills()):
            if enabled:
                self.disabled_skills.discard(skill_id)
            else:
                self.disabled_skills.add(skill_id)
            found = True
        if found:
            self.sync_skill_tool(tool_registry)
        return found

    def sync_skill_tool(self, tool_registry: ToolRegistry) -> None:
        """Registers load_mcp_skill while at least one MCP skill is active."""
        if self.active_skills():
            tool_registry.register(self.skill_tool)
        else:
            tool_registry.unregister(self.skill_tool.name)

    def skills_prompt(self) -> str:
        """System-prompt sections for MCP skills: the full instructions of
        skills configured in mcps.json, then the catalog (names and
        descriptions) of skills servers offer."""
        sections = []
        configured = [s for s in self.active_configured_skills() if s["system_instruction"]]
        if configured:
            sections.append("## MCP Server Skill Instructions\n"
                            "These apply when you use the tools of the named MCP server.\n\n"
                            + "\n\n".join(f"<!-- skill {s['id']} -->\n{s['system_instruction'].strip()}"
                                          for s in configured))
        catalog = catalog_prompt(self.active_skills())
        if catalog:
            sections.append(catalog)
        return "\n\n".join(sections)

    def load_config(self) -> MCPConfig:
        """Parses mcps.json. Each server entry is validated on its own, so a
        malformed entry is reported in config_errors instead of preventing
        every other server from loading."""
        self.config_errors = {}
        schema_path = os.path.join(os.path.dirname(self.filepath) or APP_ROOT, "mcps.schema.json")
        if not os.path.exists(schema_path):
            generate_mcps_schema(schema_path)

        if not os.path.exists(self.filepath):
            return MCPConfig()
        with open(self.filepath, "r", encoding="utf-8") as f:
            data = json.load(f)

        servers: Dict[str, MCPServerConfig] = {}
        for name, raw in (data.get("mcpServers") or {}).items():
            try:
                servers[name] = MCPServerConfig.model_validate(raw)
            except ValidationError as e:
                self.config_errors[name] = "; ".join(
                    f"{'.'.join(str(p) for p in err['loc']) or 'entry'}: {err['msg']}" for err in e.errors()
                )
        return MCPConfig(schema_url=data.get("$schema"), mcpServers=servers)

    async def initialize_all(self, tool_registry: ToolRegistry) -> None:
        """Loads config, establishes MCP connections (stdio, Streamable HTTP & SSE), builds adapters, and registers them."""
        config = self.load_config()

        for name, reason in self.config_errors.items():
            session = MCPClientSession(name, MCPServerConfig(), config_mgr=self._config_mgr)
            session.error_message = f"Invalid configuration in mcps.json: {reason}"
            self.sessions[name] = session
            self.adapters[name] = []
            self.enabled_servers[name] = True

        for name, server_cfg in config.mcpServers.items():
            session = MCPClientSession(name, server_cfg, config_mgr=self._config_mgr)
            self.sessions[name] = session
            self.load_local_skills(name)
            self.adapters[name] = []
            self.enabled_servers[name] = True

            success = await session.connect()
            if success:
                for tool_def in session.tools:
                    adapter = MCPToolAdapter(
                        server_name=name,
                        name=tool_def.get("name", "unnamed"),
                        description=tool_def.get("description", ""),
                        parameters=tool_def.get("inputSchema", {"type": "object", "properties": {}}),
                        session=session
                    )
                    self.adapters[name].append(adapter)
                    if self.global_enabled and self.enabled_servers[name]:
                        tool_registry.register(adapter)

        self.sync_skill_tool(tool_registry)

    def set_global_state(self, enabled: bool, tool_registry: ToolRegistry) -> None:
        """Globally enables or disables all MCP tools in the ToolRegistry."""
        self.global_enabled = enabled
        for server_name, adapter_list in self.adapters.items():
            should_enable = enabled and self.enabled_servers.get(server_name, True)
            for adapter in adapter_list:
                if should_enable:
                    tool_registry.register(adapter)
                else:
                    tool_registry.unregister(adapter.name)
        self.sync_skill_tool(tool_registry)

    def set_server_state(self, server_name: str, enabled: bool, tool_registry: ToolRegistry) -> bool:
        """Enables or disables a specific MCP server's tools in the ToolRegistry."""
        if server_name not in self.sessions:
            return False

        self.enabled_servers[server_name] = enabled
        adapter_list = self.adapters.get(server_name, [])
        should_enable = enabled and self.global_enabled

        for adapter in adapter_list:
            if should_enable:
                tool_registry.register(adapter)
            else:
                tool_registry.unregister(adapter.name)

        self.sync_skill_tool(tool_registry)
        return True

    def get_server_info(self) -> Dict[str, Any]:
        """Provides status and tool metadata for the /mcps command."""
        info = {}
        for name, session in self.sessions.items():
            effective_enabled = self.global_enabled and self.enabled_servers.get(name, True)
            info[name] = {
                "connected": session.is_connected,
                "enabled": effective_enabled,
                "server_enabled": self.enabled_servers.get(name, True),
                "global_enabled": self.global_enabled,
                "error": session.error_message,
                "transport": getattr(session, "transport_type", "stdio" if session.config.command else "sse"),
                "url": session.config.url,
                "command": session.config.command,
                "args": session.config.args,
                "tools": session.tools,
                "protocol_version": session.protocol_version,
                "skills": [
                    {"id": s["id"], "name": s["name"], "description": s["description"],
                     "enabled": s["enabled"], "source": "mcps.json"}
                    for s in self.configured_skills() if s["server"] == name
                ] + [
                    {"id": s.qualified_name, "name": s.name, "description": s.description,
                     "enabled": s.qualified_name not in self.disabled_skills,
                     "source": "path" if isinstance(s, LocalSkill) else "server"}
                    for s in self._local_skills_of(session) + session.skills
                ],
                "skills_error": "; ".join(e for e in (self.local_skill_errors.get(name), session.skills_error) if e) or None,
            }
        return info

    async def close_all(self):
        # Concurrently, so one slow server can't use up the caller's
        # timeout and leave the others' processes un-reaped.
        await asyncio.gather(
            *(session.close() for session in list(self.sessions.values())),
            return_exceptions=True
        )
