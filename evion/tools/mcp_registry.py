"""MCP server registry — tracks all known MCP servers.

Persists server configurations to the state store (KV namespace ``mcp_registry``)
and provides a unified view of all available tools across connected servers.
"""

from __future__ import annotations

from typing import Any

import structlog

from evion.tools.mcp_client import MCPClient, MCPServerConfig, ToolDefinition

__all__ = ["MCPRegistry"]

logger = structlog.get_logger("evion.tools.mcp_registry")

_KV_NAMESPACE = "mcp_registry"


class MCPRegistry:
    """Registry for MCP servers — tracks connected, available, and self-built servers.

    Persists server configs to the state store so they survive restarts.

    Usage::

        registry = MCPRegistry(client=mcp_client, state_store=store)
        await registry.load()
        await registry.register(MCPServerConfig(id="fs", ...))
        tools = await registry.list_all_tools()
    """

    def __init__(
        self,
        *,
        client: MCPClient,
        state_store: Any = None,
    ) -> None:
        self._client = client
        self._state = state_store
        self._servers: dict[str, MCPServerConfig] = {}

    @property
    def servers(self) -> dict[str, MCPServerConfig]:
        """Return all registered server configs."""
        return dict(self._servers)

    async def load(self) -> None:
        """Load persisted server configs from the state store."""
        if self._state is None:
            return

        try:
            stored = await self._state.kv_list(_KV_NAMESPACE)
            for key, value in stored.items():
                try:
                    config = MCPServerConfig.model_validate(value)
                    self._servers[config.id] = config
                except Exception:
                    logger.warning("mcp_registry_invalid_entry", key=key, exc_info=True)
            logger.info("mcp_registry_loaded", count=len(self._servers))
        except Exception:
            logger.warning("mcp_registry_load_failed", exc_info=True)

    async def save(self) -> None:
        """Persist all server configs to the state store."""
        if self._state is None:
            return

        for sid, config in self._servers.items():
            try:
                await self._state.kv_set(_KV_NAMESPACE, sid, config.model_dump())
            except Exception:
                logger.warning("mcp_registry_save_failed", server_id=sid, exc_info=True)

    async def register(self, config: MCPServerConfig) -> None:
        """Add a new MCP server to the registry.

        Persists the config and optionally auto-connects.
        """
        self._servers[config.id] = config
        await self._persist_one(config)
        logger.info("mcp_registry_registered", server_id=config.id, transport=config.transport)

        if config.auto_connect:
            try:
                await self._client.connect(config)
            except Exception:
                logger.warning("mcp_registry_auto_connect_failed", server_id=config.id, exc_info=True)

    async def unregister(self, server_id: str) -> None:
        """Remove an MCP server from the registry.

        Disconnects if connected and removes from persistence.
        """
        self._servers.pop(server_id, None)

        # Disconnect if connected
        if server_id in self._client.connected_servers:
            await self._client.disconnect(server_id)

        # Remove from state store
        if self._state is not None:
            try:
                await self._state.kv_delete(_KV_NAMESPACE, server_id)
            except Exception:
                logger.warning("mcp_registry_delete_failed", server_id=server_id, exc_info=True)

        logger.info("mcp_registry_unregistered", server_id=server_id)

    def list_servers(self) -> list[MCPServerConfig]:
        """Return all registered server configs."""
        return list(self._servers.values())

    async def list_all_tools(self) -> list[ToolDefinition]:
        """Aggregate tool definitions from all connected servers."""
        all_tools: list[ToolDefinition] = []
        for sid in self._client.connected_servers:
            try:
                tools = await self._client.discover_tools(sid)
                all_tools.extend(tools)
            except Exception:
                logger.warning("mcp_registry_discover_failed", server_id=sid, exc_info=True)
        return all_tools

    async def connect_auto_servers(self) -> None:
        """Connect to all servers marked as ``auto_connect=True``."""
        for config in self._servers.values():
            if config.auto_connect and config.id not in self._client.connected_servers:
                try:
                    await self._client.connect(config)
                except Exception:
                    logger.warning(
                        "mcp_registry_auto_connect_failed",
                        server_id=config.id,
                        exc_info=True,
                    )

    async def _persist_one(self, config: MCPServerConfig) -> None:
        """Persist a single server config to the state store."""
        if self._state is None:
            return
        try:
            await self._state.kv_set(_KV_NAMESPACE, config.id, config.model_dump())
        except Exception:
            logger.warning("mcp_registry_persist_failed", server_id=config.id, exc_info=True)
