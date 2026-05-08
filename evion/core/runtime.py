"""Evion core runtime — lifecycle management.

The Runtime class manages startup, the main loop, and graceful shutdown.
It will be extended by future features (event bus, tools, agent loop).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import structlog

from evion.agent.loop import EvionAgent
from evion.core.bus import EventBus
from evion.core.config import Config
from evion.core.events import SystemEvent
from evion.core.state import StateStore
from evion.interface.cli import CLIInterface
from evion.memory.context import ContextBuilder
from evion.memory.episodic import EpisodicMemory
from evion.memory.procedural import ProceduralMemory
from evion.memory.profile import ProfileManager
from evion.memory.semantic import SemanticMemory
from evion.tools.autonomy import AutonomyGate
from evion.tools.manager import ToolManager
from evion.tools.mcp_client import MCPServerConfig
from evion.utils.logging import setup_logging
from evion.watchers.manager import WatcherManager
from evion.watchers.notifications import NotificationEngine

__all__ = ["Runtime"]

logger = structlog.get_logger("evion.core.runtime")


class Runtime:
    """Core runtime for Evion — manages lifecycle and component wiring.

    Usage::

        runtime = Runtime()
        await runtime.start()
        await runtime.run()       # blocks until shutdown signal
        await runtime.shutdown()
    """

    def __init__(self) -> None:
        self._shutdown_event = asyncio.Event()
        self._config: Config | None = None
        self._bus: EventBus | None = None
        self._state: StateStore | None = None
        self._tools: ToolManager | None = None
        self._agent: EvionAgent | None = None
        self._episodic: EpisodicMemory | None = None
        self._semantic: SemanticMemory | None = None
        self._procedural: ProceduralMemory | None = None
        self._context_builder: ContextBuilder | None = None
        self._profile_manager: ProfileManager | None = None
        self._autonomy_gate: AutonomyGate | None = None
        self._watcher_manager: WatcherManager | None = None
        self._notification_engine: NotificationEngine | None = None
        self._cli: CLIInterface | None = None

    @property
    def config(self) -> Config:
        """Return the loaded config (raises if not yet started)."""
        if self._config is None:
            raise RuntimeError("Runtime not started — config not loaded yet.")
        return self._config

    @property
    def bus(self) -> EventBus:
        """Return the event bus (raises if not yet started)."""
        if self._bus is None:
            raise RuntimeError("Runtime not started — bus not created yet.")
        return self._bus

    @property
    def state(self) -> StateStore:
        """Return the state store (raises if not yet started)."""
        if self._state is None:
            raise RuntimeError("Runtime not started — state store not created yet.")
        return self._state

    @property
    def tools(self) -> ToolManager:
        """Return the tool manager (raises if not yet started)."""
        if self._tools is None:
            raise RuntimeError("Runtime not started \u2014 tool manager not created yet.")
        return self._tools

    @property
    def agent(self) -> EvionAgent:
        """Return the agent (raises if not yet started)."""
        if self._agent is None:
            raise RuntimeError("Runtime not started \u2014 agent not created yet.")
        return self._agent

    @property
    def episodic(self) -> EpisodicMemory:
        """Return the episodic memory (raises if not yet started)."""
        if self._episodic is None:
            raise RuntimeError("Runtime not started \u2014 memory not created yet.")
        return self._episodic

    @property
    def semantic(self) -> SemanticMemory:
        """Return the semantic memory (raises if not yet started)."""
        if self._semantic is None:
            raise RuntimeError("Runtime not started \u2014 memory not created yet.")
        return self._semantic

    @property
    def procedural(self) -> ProceduralMemory:
        """Return the procedural memory (raises if not yet started)."""
        if self._procedural is None:
            raise RuntimeError("Runtime not started \u2014 memory not created yet.")
        return self._procedural

    @property
    def context_builder(self) -> ContextBuilder:
        """Return the context builder (raises if not yet started)."""
        if self._context_builder is None:
            raise RuntimeError("Runtime not started \u2014 memory not created yet.")
        return self._context_builder

    @property
    def profile_manager(self) -> ProfileManager:
        """Return the profile manager (raises if not yet started)."""
        if self._profile_manager is None:
            raise RuntimeError("Runtime not started \u2014 profile not loaded yet.")
        return self._profile_manager

    @property
    def autonomy_gate(self) -> AutonomyGate:
        """Return the autonomy gate (raises if not yet started)."""
        if self._autonomy_gate is None:
            raise RuntimeError("Runtime not started \u2014 autonomy gate not created yet.")
        return self._autonomy_gate

    @property
    def watcher_manager(self) -> WatcherManager:
        """Return the watcher manager (raises if not yet started)."""
        if self._watcher_manager is None:
            raise RuntimeError("Runtime not started \u2014 watcher manager not created yet.")
        return self._watcher_manager

    @property
    def notification_engine(self) -> NotificationEngine:
        """Return the notification engine (raises if not yet started)."""
        if self._notification_engine is None:
            raise RuntimeError("Runtime not started \u2014 notification engine not created yet.")
        return self._notification_engine

    @property
    def cli(self) -> CLIInterface:
        """Return the CLI interface (raises if not yet started)."""
        if self._cli is None:
            raise RuntimeError("Runtime not started \u2014 CLI not created yet.")
        return self._cli

    async def start(self) -> None:
        """Initialize all components in the correct order."""
        # 1. Load configuration
        try:
            self._config = Config.load()
        except FileNotFoundError as exc:
            # Using print() because logging is not yet configured at this point
            print(f"Warning: {exc}")
            print("Using default configuration. Copy config.example.yaml to config.yaml.")
            self._config = Config()

        # 2. Set up logging (must happen before anything else logs)
        setup_logging(self._config.logging)

        # 3. Ensure data directory exists
        data_dir = Path(self._config.core.data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)

        logger.info("evion_starting", version="0.1.0", data_dir=str(data_dir))

        # 4. Initialize and start the event bus
        self._bus = EventBus()
        await self._bus.start()

        # 5. Initialize the state store
        self._state = StateStore(
            db_path=self._config.memory.db_path,
            fts_enabled=self._config.memory.fts_enabled,
        )
        await self._state.init()

        # 6. Initialize the tool manager
        mcp_configs = [
            MCPServerConfig(
                id=s.id,
                name=s.name,
                transport=s.transport,
                command=s.command,
                url=s.url,
                env=s.env,
                auto_connect=s.auto_connect,
            )
            for s in self._config.tools.mcp_servers
        ]
        self._tools = ToolManager(
            state_store=self._state,
            terminal_enabled=self._config.tools.terminal_enabled,
            terminal_blocklist=self._config.tools.terminal_blocklist or None,
            terminal_timeout=self._config.tools.terminal_timeout,
            tools_dir=self._config.tools.tools_dir,
            mcp_server_configs=mcp_configs,
        )
        await self._tools.initialize()

        # 6.5. Initialize memory subsystem
        self._episodic = EpisodicMemory(self._state)
        self._semantic = SemanticMemory(self._state)
        self._procedural = ProceduralMemory(self._state)
        self._context_builder = ContextBuilder(
            episodic=self._episodic,
            semantic=self._semantic,
            procedural=self._procedural,
        )
        logger.info("memory_initialized")

        # 6.6. Load user profile
        self._profile_manager = ProfileManager(self._state)
        profile = await self._profile_manager.load()

        # Pre-seed from config if profile is empty and config has values
        if profile.is_empty:
            pcfg = self._config.profile
            seed: dict[str, str] = {}
            if pcfg.name:
                seed["name"] = pcfg.name
            if pcfg.timezone:
                seed["timezone"] = pcfg.timezone
            if pcfg.language:
                seed["language"] = pcfg.language
            if pcfg.location:
                seed["location"] = pcfg.location
            if pcfg.response_style:
                seed["response_style"] = pcfg.response_style
            if pcfg.communication_style:
                seed["communication_style"] = pcfg.communication_style
            if seed:
                await self._profile_manager.update_and_save(**seed)
                logger.info("profile_seeded_from_config", fields=list(seed.keys()))

        # 6.7. Initialize the autonomy gate
        acfg = self._config.autonomy
        self._autonomy_gate = AutonomyGate(
            state_store=self._state,
            enabled=acfg.enabled,
            approval_timeout=acfg.approval_timeout,
            trust_decay_days=acfg.trust_decay_days,
            emergency_categories=acfg.emergency_categories,
        )
        await self._autonomy_gate.load()
        logger.info("autonomy_gate_initialized", enabled=acfg.enabled)

        # 6.8. Initialize watcher manager and notification engine
        wcfg = self._config.watchers
        ncfg = self._config.notifications
        self._watcher_manager = WatcherManager(
            state_store=self._state,
            tool_manager=self._tools,
            bus=self._bus,
            default_interval=wcfg.default_interval,
            max_consecutive_failures=wcfg.max_consecutive_failures,
        )
        self._notification_engine = NotificationEngine(
            bus=self._bus,
            digest_interval=ncfg.digest_interval,
            dedup_cooldown=ncfg.dedup_cooldown,
        )
        await self._watcher_manager.start()
        await self._notification_engine.start()
        logger.info("watchers_initialized")

        # 7. Initialize the agent
        agent_cfg = self._config.agent
        self._agent = EvionAgent(
            bus=self._bus,
            tool_manager=self._tools,
            state_store=self._state,
            model=agent_cfg.model,
            temperature=agent_cfg.temperature,
            max_tokens=agent_cfg.max_tokens,
            personality=agent_cfg.personality,
            max_reflection_retries=agent_cfg.max_reflection_retries,
            context_builder=self._context_builder,
            max_context_tokens=self._config.memory.max_context_tokens,
            profile_manager=self._profile_manager,
            autonomy_gate=self._autonomy_gate,
            watcher_manager=self._watcher_manager,
        )
        await self._agent.start()

        # 8. Initialize the CLI interface
        self._cli = CLIInterface(bus=self._bus, runtime=self)
        await self._cli.start()
        logger.info("cli_initialized")

        # Publish startup system event
        await self._bus.publish(SystemEvent(
            source="runtime",
            system_type="startup",
            details="Evion runtime started",
        ))

    async def run(self) -> None:
        """Main loop \u2014 runs the CLI REPL alongside the event loop.

        The CLI runs as a concurrent task.  When it exits (user types
        ``/quit``), the runtime shuts down.
        """
        logger.info("evion_running", msg="Evion is running. Press Ctrl+C to stop.")

        if self._cli is not None:
            cli_task = asyncio.create_task(self._cli.run())
            # Wait for either CLI exit or external shutdown signal
            shutdown_task = asyncio.create_task(self._shutdown_event.wait())
            done, pending = await asyncio.wait(
                [cli_task, shutdown_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        else:
            await self._shutdown_event.wait()

    async def shutdown(self) -> None:
        """Graceful shutdown with timeout."""
        timeout = self._config.core.shutdown_timeout if self._config else 10.0
        logger.info("evion_shutting_down", timeout=timeout)

        try:
            await asyncio.wait_for(self._cleanup(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("evion_shutdown_timeout", timeout=timeout)

        logger.info("evion_stopped")

    async def _cleanup(self) -> None:
        """Internal cleanup \u2014 shut down components in reverse order."""
        # Stop the CLI first
        if self._cli is not None:
            await self._cli.stop()

        # Stop the agent
        if self._agent is not None:
            await self._agent.stop()

        # Stop notification engine and watcher manager
        if self._notification_engine is not None:
            await self._notification_engine.stop()
        if self._watcher_manager is not None:
            await self._watcher_manager.stop()

        # Shut down the tool manager (disconnects MCP servers)
        if self._tools is not None:
            await self._tools.shutdown()

        # Stop the event bus (drain queues, cancel dispatch tasks)
        if self._bus is not None:
            await self._bus.publish(SystemEvent(
                source="runtime",
                system_type="shutdown",
                details="Evion runtime shutting down",
            ))
            await self._bus.stop()

        # Close the state store
        if self._state is not None:
            await self._state.close()

    def request_shutdown(self) -> None:
        """Signal the runtime to begin shutdown (thread-safe)."""
        self._shutdown_event.set()
