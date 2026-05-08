"""MCP client — connect to MCP servers and call tools dynamically.

Uses the MCP Python SDK to connect via stdio or SSE transport,
discover available tools, and invoke them.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import Any

import structlog
from pydantic import BaseModel, Field

__all__ = ["MCPClient", "MCPServerConfig", "ToolDefinition"]

logger = structlog.get_logger("evion.tools.mcp_client")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server connection."""

    id: str = Field(description="Unique identifier for this server")
    name: str = Field(default="", description="Human-friendly name")
    transport: str = Field(default="stdio", description="Transport type: stdio or sse")
    command: list[str] = Field(default_factory=list, description="Command to launch (stdio)")
    url: str = Field(default="", description="URL to connect to (SSE)")
    env: dict[str, str] = Field(default_factory=dict, description="Extra env vars for the server process")
    auto_connect: bool = Field(default=True, description="Connect on startup")
    built_by: str = Field(default="manual", description="Origin: manual, agent, external")


class ToolDefinition(BaseModel):
    """A tool definition in JSON Schema canonical format.

    Compatible with LLM function calling — contains name, description,
    and input schema.
    """

    name: str = Field(description="Tool name")
    description: str = Field(default="", description="Human-readable description")
    input_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema for tool input parameters",
    )
    server_id: str = Field(default="", description="ID of the MCP server providing this tool")


# ---------------------------------------------------------------------------
# Per-server connection wrapper
# ---------------------------------------------------------------------------

class _ServerConnection:
    """Manages the lifecycle of a single MCP server connection."""

    __slots__ = ("config", "session", "_exit_stack", "_read_stream", "_write_stream")

    def __init__(self, config: MCPServerConfig) -> None:
        self.config = config
        self.session: Any = None  # mcp.ClientSession
        self._exit_stack: AsyncExitStack | None = None
        self._read_stream: Any = None
        self._write_stream: Any = None


# ---------------------------------------------------------------------------
# MCPClient
# ---------------------------------------------------------------------------

class MCPClient:
    """Client that connects to MCP servers, discovers tools, and calls them.

    Supports both stdio (local) and SSE (remote) transports.

    Usage::

        client = MCPClient()
        await client.connect(MCPServerConfig(id="fs", command=["npx", "..."]))
        tools = await client.discover_tools("fs")
        result = await client.call_tool("fs", "read_file", {"path": "/tmp/x"})
        await client.disconnect("fs")
    """

    def __init__(self) -> None:
        self._connections: dict[str, _ServerConnection] = {}
        self._reconnect_tasks: dict[str, asyncio.Task[None]] = {}

    @property
    def connected_servers(self) -> list[str]:
        """Return IDs of currently connected servers."""
        return [sid for sid, conn in self._connections.items() if conn.session is not None]

    async def connect(self, config: MCPServerConfig) -> None:
        """Connect to an MCP server.

        Supports ``stdio`` and ``sse`` transports.
        """
        if config.id in self._connections:
            logger.warning("mcp_already_connected", server_id=config.id)
            return

        conn = _ServerConnection(config)

        try:
            if config.transport == "stdio":
                await self._connect_stdio(conn)
            elif config.transport == "sse":
                await self._connect_sse(conn)
            else:
                raise ValueError(f"Unknown transport: {config.transport}")

            self._connections[config.id] = conn
            logger.info("mcp_connected", server_id=config.id, transport=config.transport)

        except Exception:
            logger.error("mcp_connect_failed", server_id=config.id, exc_info=True)
            raise

    async def _connect_stdio(self, conn: _ServerConnection) -> None:
        """Establish a stdio connection to a local MCP server."""
        from mcp import ClientSession
        from mcp.client.stdio import StdioServerParameters, stdio_client

        if not conn.config.command:
            raise ValueError(f"Server {conn.config.id}: stdio transport requires 'command'")

        params = StdioServerParameters(
            command=conn.config.command[0],
            args=conn.config.command[1:] if len(conn.config.command) > 1 else [],
            env={**conn.config.env} if conn.config.env else None,
        )

        conn._exit_stack = AsyncExitStack()
        transport = await conn._exit_stack.enter_async_context(stdio_client(params))
        conn._read_stream, conn._write_stream = transport
        conn.session = await conn._exit_stack.enter_async_context(
            ClientSession(conn._read_stream, conn._write_stream)
        )
        await conn.session.initialize()

    async def _connect_sse(self, conn: _ServerConnection) -> None:
        """Establish an SSE connection to a remote MCP server."""
        from mcp import ClientSession
        from mcp.client.sse import sse_client

        if not conn.config.url:
            raise ValueError(f"Server {conn.config.id}: SSE transport requires 'url'")

        conn._exit_stack = AsyncExitStack()
        transport = await conn._exit_stack.enter_async_context(sse_client(conn.config.url))
        conn._read_stream, conn._write_stream = transport
        conn.session = await conn._exit_stack.enter_async_context(
            ClientSession(conn._read_stream, conn._write_stream)
        )
        await conn.session.initialize()

    async def disconnect(self, server_id: str) -> None:
        """Disconnect from an MCP server."""
        conn = self._connections.pop(server_id, None)
        if conn is None:
            logger.warning("mcp_not_connected", server_id=server_id)
            return

        # Cancel any reconnect task
        task = self._reconnect_tasks.pop(server_id, None)
        if task is not None:
            task.cancel()

        if conn._exit_stack is not None:
            try:
                await conn._exit_stack.aclose()
            except Exception:
                logger.warning("mcp_disconnect_error", server_id=server_id, exc_info=True)

        conn.session = None
        logger.info("mcp_disconnected", server_id=server_id)

    async def disconnect_all(self) -> None:
        """Disconnect from all connected servers."""
        server_ids = list(self._connections.keys())
        for sid in server_ids:
            await self.disconnect(sid)

    async def discover_tools(self, server_id: str) -> list[ToolDefinition]:
        """List tools available on a connected server."""
        conn = self._connections.get(server_id)
        if conn is None or conn.session is None:
            raise RuntimeError(f"Server {server_id} is not connected")

        try:
            result = await conn.session.list_tools()
        except Exception:
            logger.error("mcp_discover_tools_failed", server_id=server_id, exc_info=True)
            raise

        tools: list[ToolDefinition] = []
        for tool in result.tools:
            tools.append(ToolDefinition(
                name=tool.name,
                description=tool.description or "",
                input_schema=tool.inputSchema if hasattr(tool, "inputSchema") else {},
                server_id=server_id,
            ))

        logger.info("mcp_tools_discovered", server_id=server_id, count=len(tools))
        return tools

    async def call_tool(
        self,
        server_id: str,
        tool_name: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke a tool on a connected MCP server.

        Returns a dict with ``content`` (list of content blocks) and ``isError``.
        """
        conn = self._connections.get(server_id)
        if conn is None or conn.session is None:
            raise RuntimeError(f"Server {server_id} is not connected")

        try:
            result = await conn.session.call_tool(tool_name, arguments=params or {})
        except Exception:
            logger.error(
                "mcp_call_tool_failed",
                server_id=server_id,
                tool_name=tool_name,
                exc_info=True,
            )
            raise

        # Convert content blocks to serializable dicts
        content_items = []
        for item in result.content:
            if hasattr(item, "text"):
                content_items.append({"type": "text", "text": item.text})
            elif hasattr(item, "data"):
                content_items.append({"type": "resource", "data": str(item.data)})
            else:
                content_items.append({"type": "unknown", "value": str(item)})

        return {
            "content": content_items,
            "isError": getattr(result, "isError", False),
        }

    async def reconnect(self, server_id: str, *, max_retries: int = 5) -> None:
        """Attempt to reconnect to a server with exponential backoff."""
        conn = self._connections.get(server_id)
        if conn is None:
            raise RuntimeError(f"Server {server_id} is not known")

        config = conn.config
        await self.disconnect(server_id)

        for attempt in range(1, max_retries + 1):
            try:
                await self.connect(config)
                logger.info("mcp_reconnected", server_id=server_id, attempt=attempt)
                return
            except Exception:
                delay = min(2 ** attempt, 60)
                logger.warning(
                    "mcp_reconnect_retry",
                    server_id=server_id,
                    attempt=attempt,
                    delay=delay,
                )
                await asyncio.sleep(delay)

        logger.error("mcp_reconnect_failed", server_id=server_id, max_retries=max_retries)
