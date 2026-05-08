"""Unified tool manager — single interface for all tool access.

Aggregates terminal, MCP tools, and self-built tools into a single
``get_available_tools()`` / ``execute_tool()`` API.  Framework-agnostic —
does not know about ADK or any specific LLM framework.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.tools.mcp_client import MCPClient, MCPServerConfig, ToolDefinition
from evion.tools.mcp_registry import MCPRegistry
from evion.tools.terminal import Terminal, TerminalResult
from evion.tools.builder import ToolBuilder, ToolProposal

__all__ = ["ToolManager", "ToolExecutionResult"]

logger = structlog.get_logger("evion.tools.manager")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class ToolExecutionResult(BaseModel):
    """Result from executing any tool through the ToolManager."""

    tool_name: str = Field(description="Name of the tool that was called")
    success: bool = Field(default=True, description="Whether the call succeeded")
    result: Any = Field(default=None, description="Tool output data")
    error: str | None = Field(default=None, description="Error message if failed")
    duration_ms: int = Field(default=0, description="Execution time in milliseconds")


# ---------------------------------------------------------------------------
# Terminal tool definition (always available)
# ---------------------------------------------------------------------------

_TERMINAL_TOOL = ToolDefinition(
    name="terminal",
    description="Execute shell commands on the host system. Returns stdout, stderr, exit code.",
    input_schema={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The shell command to execute",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds (default: 30)",
                "default": 30,
            },
            "cwd": {
                "type": "string",
                "description": "Working directory (optional)",
            },
        },
        "required": ["command"],
    },
    server_id="__builtin__",
)


# ---------------------------------------------------------------------------
# ToolManager
# ---------------------------------------------------------------------------

class ToolManager:
    """Single interface for the agent to access all tools.

    Aggregates tools from:
    - Terminal (always available if enabled)
    - MCP servers (via MCPClient + MCPRegistry)
    - Self-built tools (via ToolBuilder)

    Usage::

        manager = ToolManager(state_store=store, terminal_enabled=True)
        await manager.initialize()
        tools = await manager.get_available_tools()
        result = await manager.execute_tool("terminal", {"command": "ls"})
        await manager.shutdown()
    """

    def __init__(
        self,
        *,
        state_store: Any = None,
        terminal_enabled: bool = True,
        terminal_blocklist: list[str] | None = None,
        terminal_default_cwd: str | None = None,
        terminal_timeout: int = 30,
        terminal_env: dict[str, str] | None = None,
        tools_dir: str = "tools",
        mcp_server_configs: list[MCPServerConfig] | None = None,
    ) -> None:
        self._state = state_store
        self._terminal_enabled = terminal_enabled
        self._tools_dir = tools_dir

        # Sub-components
        self._terminal: Terminal | None = None
        if terminal_enabled:
            self._terminal = Terminal(
                state_store=state_store,
                blocklist=terminal_blocklist,
                default_cwd=terminal_default_cwd,
                default_timeout=terminal_timeout,
                extra_env=terminal_env,
            )

        self._mcp_client = MCPClient()
        self._registry = MCPRegistry(client=self._mcp_client, state_store=state_store)
        self._builder = ToolBuilder(
            state_store=state_store,
            registry=self._registry,
            tools_dir=tools_dir,
        )

        # Pre-configured MCP servers from config
        self._initial_configs = mcp_server_configs or []

    @property
    def terminal(self) -> Terminal | None:
        """Return the terminal instance (None if disabled)."""
        return self._terminal

    @property
    def mcp_client(self) -> MCPClient:
        """Return the MCP client."""
        return self._mcp_client

    @property
    def registry(self) -> MCPRegistry:
        """Return the MCP registry."""
        return self._registry

    @property
    def builder(self) -> ToolBuilder:
        """Return the tool builder."""
        return self._builder

    async def initialize(self) -> None:
        """Initialize all tool sub-systems.

        - Load registry from state store
        - Register config-defined MCP servers
        - Auto-connect servers marked auto_connect=True
        - Load pending tool proposals
        """
        # Load persisted registry and proposals
        await self._registry.load()
        await self._builder.load()

        # Register servers from config (if not already registered)
        for config in self._initial_configs:
            if config.id not in self._registry.servers:
                await self._registry.register(config)

        # Auto-connect
        await self._registry.connect_auto_servers()

        logger.info(
            "tool_manager_initialized",
            terminal_enabled=self._terminal_enabled,
            registered_servers=len(self._registry.servers),
            connected_servers=len(self._mcp_client.connected_servers),
        )

    async def shutdown(self) -> None:
        """Shut down all tool sub-systems."""
        await self._registry.save()
        await self._mcp_client.disconnect_all()
        logger.info("tool_manager_shutdown")

    async def get_available_tools(self) -> list[ToolDefinition]:
        """Return all available tool definitions (LLM-compatible JSON Schema).

        Includes:
        - Terminal tool (if enabled)
        - All tools from connected MCP servers
        """
        tools: list[ToolDefinition] = []

        if self._terminal_enabled:
            tools.append(_TERMINAL_TOOL)

        try:
            mcp_tools = await self._registry.list_all_tools()
            tools.extend(mcp_tools)
        except Exception:
            logger.warning("tool_manager_mcp_tools_failed", exc_info=True)

        return tools

    async def execute_tool(
        self,
        tool_name: str,
        params: dict[str, Any] | None = None,
    ) -> ToolExecutionResult:
        """Execute a tool by name, routing to the correct backend.

        Args:
            tool_name: Name of the tool to execute.
            params: Tool-specific parameters.

        Returns:
            ToolExecutionResult with success status, result data, and timing.
        """
        params = params or {}
        start = time.monotonic()

        try:
            if tool_name == "terminal":
                result = await self._execute_terminal(params)
            else:
                result = await self._execute_mcp_tool(tool_name, params)

            duration_ms = int((time.monotonic() - start) * 1000)
            result.duration_ms = duration_ms

            # Log execution to state store
            await self._log_execution(result)
            return result

        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            result = ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                error=str(exc),
                duration_ms=duration_ms,
            )
            await self._log_execution(result)
            return result

    async def _execute_terminal(self, params: dict[str, Any]) -> ToolExecutionResult:
        """Execute a terminal command."""
        if self._terminal is None:
            return ToolExecutionResult(
                tool_name="terminal",
                success=False,
                error="Terminal is disabled",
            )

        command = params.get("command", "")
        if not command:
            return ToolExecutionResult(
                tool_name="terminal",
                success=False,
                error="Missing required parameter: command",
            )

        terminal_result = await self._terminal.execute(
            command,
            timeout=params.get("timeout"),
            cwd=params.get("cwd"),
        )

        success = terminal_result.exit_code == 0 and not terminal_result.timed_out

        return ToolExecutionResult(
            tool_name="terminal",
            success=success,
            result=terminal_result.model_dump(),
            error=terminal_result.stderr if not success else None,
        )

    async def _execute_mcp_tool(
        self,
        tool_name: str,
        params: dict[str, Any],
    ) -> ToolExecutionResult:
        """Execute an MCP tool — find the server and call it."""
        # Find which server provides this tool
        for sid in self._mcp_client.connected_servers:
            try:
                tools = await self._mcp_client.discover_tools(sid)
                for tool in tools:
                    if tool.name == tool_name:
                        result = await self._mcp_client.call_tool(sid, tool_name, params)
                        is_error = result.get("isError", False)
                        return ToolExecutionResult(
                            tool_name=tool_name,
                            success=not is_error,
                            result=result.get("content", []),
                            error="Tool returned error" if is_error else None,
                        )
            except Exception:
                logger.warning(
                    "tool_manager_mcp_search_error",
                    server_id=sid,
                    tool_name=tool_name,
                    exc_info=True,
                )

        return ToolExecutionResult(
            tool_name=tool_name,
            success=False,
            error=f"Tool '{tool_name}' not found on any connected MCP server",
        )

    async def _log_execution(self, result: ToolExecutionResult) -> None:
        """Log tool execution to the state store for audit trail."""
        if self._state is None:
            return

        try:
            await self._state.kv_set(
                "tool_executions",
                f"exec_{uuid.uuid4()}",
                result.model_dump(),
            )
        except Exception:
            logger.warning("tool_manager_audit_log_failed", tool_name=result.tool_name, exc_info=True)
