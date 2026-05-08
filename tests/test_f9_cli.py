"""Tests for F9 — CLI Interface.

Covers all acceptance criteria:
  AC1: CLIInterface can be created and started
  AC2: User input publishes Command events on the bus
  AC3: OutgoingMessage events are captured by the CLI
  AC4: Notification events are displayed inline
  AC5: Approval requests display and respond with y/n
  AC6: /status shows runtime information
  AC7: /tools lists all available tools
  AC8: /quit triggers graceful shutdown
  AC9: Input history (prompt_toolkit session exists)
  AC10: CLI coexists with async event loop without blocking
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from evion.core.bus import EventBus
from evion.core.events import (
    ApprovalRequest,
    ApprovalResponse,
    Command,
    Event,
    Notification,
    OutgoingMessage,
    Priority,
    SystemEvent,
)
from evion.interface.cli import CLIInterface, _URGENCY_STYLES, _RISK_STYLES, _RESET


# ============================================================================
# Helpers
# ============================================================================

def _make_bus() -> EventBus:
    """Create and start an event bus synchronously for testing."""
    bus = EventBus()
    asyncio.run(_start_bus(bus))
    return bus


async def _start_bus(bus: EventBus) -> None:
    await bus.start()


async def _start_and_stop(bus: EventBus, cli: CLIInterface) -> None:
    """Helper: start the bus and CLI, yield for test, then stop."""
    await bus.start()
    await cli.start()
    yield  # noqa: this is conceptual — tests do it inline
    await cli.stop()
    await bus.stop()


class _FakeRuntime:
    """Minimal runtime fake for testing slash commands."""

    def __init__(self) -> None:
        self._shutdown_requested = False
        self._tools = _FakeToolManager()
        self._episodic = _FakeEpisodicMemory()
        self._semantic = _FakeSemanticMemory()
        self._procedural = _FakeProceduralMemory()
        self._profile_manager = _FakeProfileManager()
        self._autonomy_gate = _FakeAutonomyGate()

    @property
    def tools(self):
        return self._tools

    @property
    def episodic(self):
        return self._episodic

    @property
    def semantic(self):
        return self._semantic

    @property
    def procedural(self):
        return self._procedural

    @property
    def profile_manager(self):
        return self._profile_manager

    @property
    def autonomy_gate(self):
        return self._autonomy_gate

    def request_shutdown(self) -> None:
        self._shutdown_requested = True


class _FakeToolDef:
    def __init__(self, name: str, desc: str = "") -> None:
        self.name = name
        self.description = desc


class _FakeToolManager:
    def __init__(self) -> None:
        self.registry = _FakeRegistry()
        self.mcp_client = _FakeMCPClient()
        self.builder = _FakeBuilder()

    async def get_available_tools(self) -> list:
        return [
            _FakeToolDef("terminal", "Execute shell commands"),
            _FakeToolDef("web_search", "Search the web"),
        ]


class _FakeRegistry:
    servers: dict = {}


class _FakeMCPClient:
    connected_servers: dict = {}


class _FakeBuilder:
    proposals: dict = {}


class _FakeEpisodicMemory:
    async def count(self) -> int:
        return 42


class _FakeSemanticMemory:
    async def get_all_facts(self) -> list:
        return [{"fact": "test"}] * 5


class _FakeProceduralMemory:
    async def get_all_procedures(self) -> list:
        return [{"proc": "test"}] * 3


class _FakeProfile:
    name = "Ahmed"
    timezone = "UTC+5"
    language = "English"
    location = "Islamabad"
    response_style = "concise"
    topics: list = []
    custom: dict = {}


class _FakeProfileManager:
    @property
    def profile(self):
        return _FakeProfile()


class _FakeAutonomyGate:
    enabled = True

    def get_trust_summary(self) -> dict:
        return {
            "read_only": 1.0,
            "creative": 0.5,
            "system": 0.2,
            "communication": 0.2,
            "financial": 0.1,
            "destructive": 0.1,
        }

    def resolve_approval(self, request_id: str, approved: bool) -> None:
        pass


# ============================================================================
# AC1: CLIInterface can be created and started
# ============================================================================

class TestAC1_Creation:
    """CLI interface can be created and started."""

    def test_create_interface(self) -> None:
        bus = EventBus()
        cli = CLIInterface(bus=bus)
        assert cli.running is False
        assert cli.prompt_string == "evion> "

    def test_custom_prompt(self) -> None:
        bus = EventBus()
        cli = CLIInterface(bus=bus, prompt_string="test> ")
        assert cli.prompt_string == "test> "

    def test_start_subscribes_to_bus(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert cli.running is True
            assert cli._session is not None
            assert len(cli._sub_ids) == 4  # outgoing, notification, approval, system
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_stop_unsubscribes(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert cli.running is True
            await cli.stop()
            assert cli.running is False
            assert len(cli._sub_ids) == 0
            await bus.stop()
        asyncio.run(_test())

    def test_with_runtime(self) -> None:
        bus = EventBus()
        runtime = _FakeRuntime()
        cli = CLIInterface(bus=bus, runtime=runtime)
        assert cli._runtime is runtime


# ============================================================================
# AC2: User input publishes Command events on the bus
# ============================================================================

class TestAC2_InputToCommand:
    """User input is published as Command events."""

    def test_send_and_wait_publishes_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            captured: list[Event] = []

            async def _capture(event: Event) -> None:
                captured.append(event)
                # Simulate agent response to unblock wait
                await bus.publish(OutgoingMessage(
                    source="agent",
                    channel="cli",
                    recipient="default",
                    content="Test response",
                ))

            bus.subscribe(_capture, event_types=["command"])

            await cli._send_and_wait("Hello agent")
            assert len(captured) == 1
            assert isinstance(captured[0], Command)
            assert captured[0].raw_input == "Hello agent"
            assert captured[0].source == "cli"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_send_and_wait_timeout(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Don't publish any response — should timeout
            # Use a short internal timeout by mocking asyncio.wait_for
            original_wait_for = asyncio.wait_for

            async def quick_timeout(coro, timeout=None):
                return await original_wait_for(coro, timeout=0.05)

            with patch("evion.interface.cli.asyncio.wait_for", side_effect=asyncio.TimeoutError):
                await cli._send_and_wait("Hello")

            # Should not crash — just prints timeout message
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC3: OutgoingMessage events are captured by the CLI
# ============================================================================

class TestAC3_ResponseDisplay:
    """Agent responses are displayed as they arrive."""

    def test_outgoing_message_captured(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Publish an outgoing message
            await bus.publish(OutgoingMessage(
                source="agent",
                channel="cli",
                recipient="default",
                content="Hello user!",
            ))
            await asyncio.sleep(0.1)

            assert len(cli._response_buffer) == 1
            assert cli._response_buffer[0] == "Hello user!"
            assert cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_multi_part_response(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="Part 1",
            ))
            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="Part 2",
            ))
            await asyncio.sleep(0.1)

            assert len(cli._response_buffer) == 2
            assert cli._response_buffer[0] == "Part 1"
            assert cli._response_buffer[1] == "Part 2"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_empty_content_not_added(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="",
            ))
            await asyncio.sleep(0.1)

            assert len(cli._response_buffer) == 0

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC4: Notification events are displayed inline
# ============================================================================

class TestAC4_Notifications:
    """Proactive notifications appear without disrupting input."""

    def test_notification_handler_called(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Publish notification — should not crash
            await bus.publish(Notification(
                source="watcher",
                urgency="high",
                title="Alert",
                body="Something happened",
            ))
            await asyncio.sleep(0.1)

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_urgency_styles_defined(self) -> None:
        assert "critical" in _URGENCY_STYLES
        assert "high" in _URGENCY_STYLES
        assert "normal" in _URGENCY_STYLES
        assert "low" in _URGENCY_STYLES

    def test_critical_has_bold_red(self) -> None:
        assert "\033[1;31m" in _URGENCY_STYLES["critical"]

    def test_low_is_dimmed(self) -> None:
        assert "\033[2m" in _URGENCY_STYLES["low"]


# ============================================================================
# AC5: Approval requests display and respond
# ============================================================================

class TestAC5_ApprovalHandling:
    """Approval requests display clearly with y/n prompt."""

    def test_approval_request_queued(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            request = ApprovalRequest(
                source="autonomy_gate",
                request_id="test-123",
                tool_name="rm",
                risk_level="critical",
                category="destructive",
                reason="Dangerous command",
            )
            await bus.publish(request)
            await asyncio.sleep(0.1)

            assert "test-123" in cli._pending_approvals
            assert not cli._approval_queue.empty()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_response_published(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            captured_responses: list[Event] = []

            async def _capture(event: Event) -> None:
                captured_responses.append(event)

            bus.subscribe(_capture, event_types=["approval_response"])

            request = ApprovalRequest(
                source="autonomy_gate",
                request_id="test-456",
                tool_name="rm",
                risk_level="critical",
                category="destructive",
                reason="Dangerous",
            )
            cli._pending_approvals[request.request_id] = request

            # Mock prompt to return "y"
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            await cli._display_approval_prompt(request)
            await asyncio.sleep(0.1)

            assert len(captured_responses) == 1
            resp = captured_responses[0]
            assert isinstance(resp, ApprovalResponse)
            assert resp.request_id == "test-456"
            assert resp.approved is True

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_rejection(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            captured: list[Event] = []

            async def _capture(event: Event) -> None:
                captured.append(event)

            bus.subscribe(_capture, event_types=["approval_response"])

            request = ApprovalRequest(
                source="autonomy_gate",
                request_id="test-789",
                tool_name="delete_all",
                risk_level="high",
                category="destructive",
            )
            cli._pending_approvals[request.request_id] = request
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="n")

            await cli._display_approval_prompt(request)
            await asyncio.sleep(0.1)

            assert len(captured) == 1
            assert captured[0].approved is False

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_risk_styles_defined(self) -> None:
        for level in ("critical", "high", "medium", "low", "none"):
            assert level in _RISK_STYLES

    def test_approval_removed_from_pending(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            request = ApprovalRequest(
                source="gate",
                request_id="rem-1",
                tool_name="x",
                risk_level="low",
                category="system",
            )
            cli._pending_approvals[request.request_id] = request
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            await cli._display_approval_prompt(request)
            assert "rem-1" not in cli._pending_approvals

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC6: /status shows runtime information
# ============================================================================

class TestAC6_StatusCommand:
    """/status shows runtime status."""

    def test_status_with_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            runtime = _FakeRuntime()
            cli = CLIInterface(bus=bus, runtime=runtime)
            await cli.start()

            # Should not crash
            await cli._handle_status()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Should not crash even without runtime
            await cli._handle_status()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_uptime_tracked(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            assert cli._start_time > 0

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC7: /tools lists all available tools
# ============================================================================

class TestAC7_ToolsCommand:
    """/tools lists available tools."""

    def test_tools_with_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            runtime = _FakeRuntime()
            cli = CLIInterface(bus=bus, runtime=runtime)
            await cli.start()

            await cli._handle_tools()
            # Should display 2 tools from _FakeToolManager

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await cli._handle_tools()
            # Should print "Runtime not available"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC8: /quit triggers graceful shutdown
# ============================================================================

class TestAC8_QuitCommand:
    """/quit triggers graceful shutdown."""

    def test_quit_returns_true(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            result = await cli._handle_quit()
            assert result is True
            assert cli.running is False

            await bus.stop()
        asyncio.run(_test())

    def test_quit_requests_shutdown(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            runtime = _FakeRuntime()
            cli = CLIInterface(bus=bus, runtime=runtime)
            await cli.start()

            await cli._handle_quit()
            assert runtime._shutdown_requested is True

            await bus.stop()
        asyncio.run(_test())

    def test_exit_also_works(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            result = await cli._handle_slash_command("/exit")
            assert result is True

            await bus.stop()
        asyncio.run(_test())

    def test_slash_command_dispatch(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            # Test various commands don't return True (only quit does)
            for cmd in ("/status", "/tools", "/watchers", "/memory",
                        "/profile", "/proposals", "/trust", "/help"):
                result = await cli._handle_slash_command(cmd)
                assert result is not True, f"{cmd} should not quit"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC9: Input history
# ============================================================================

class TestAC9_InputHistory:
    """Input history works (prompt_toolkit session)."""

    def test_session_created(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            assert cli._session is not None
            # PromptSession supports history
            assert hasattr(cli._session, "history")

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC10: CLI coexists with async event loop
# ============================================================================

class TestAC10_AsyncCoexistence:
    """CLI coexists with event loop without blocking."""

    def test_cli_is_async(self) -> None:
        """All CLI methods are async."""
        assert inspect.iscoroutinefunction(CLIInterface.start)
        assert inspect.iscoroutinefunction(CLIInterface.stop)
        assert inspect.iscoroutinefunction(CLIInterface.run)

    def test_event_handlers_are_async(self) -> None:
        bus = EventBus()
        cli = CLIInterface(bus=bus)
        assert inspect.iscoroutinefunction(cli._on_outgoing_message)
        assert inspect.iscoroutinefunction(cli._on_notification)
        assert inspect.iscoroutinefunction(cli._on_approval_request)
        assert inspect.iscoroutinefunction(cli._on_system_event)

    def test_bus_events_delivered_during_operation(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Bus is running, events should be delivered to handlers
            delivered = asyncio.Event()

            original_handler = cli._on_outgoing_message

            async def patched_handler(event: Event) -> None:
                await original_handler(event)
                delivered.set()

            # Replace handler and re-subscribe
            await cli.stop()
            cli._running = True
            cli._sub_ids.append(
                bus.subscribe(patched_handler, event_types=["outgoing_message"])
            )

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="test",
            ))

            await asyncio.wait_for(delivered.wait(), timeout=2.0)
            assert delivered.is_set()

            for sid in cli._sub_ids:
                bus.unsubscribe(sid)
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Slash commands — additional coverage
# ============================================================================

class TestSlashCommands:
    """Additional slash command coverage."""

    def test_unknown_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            result = await cli._handle_slash_command("/badcmd")
            assert result is False

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_memory_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            await cli._handle_memory()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_profile_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            await cli._handle_profile()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_proposals_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            await cli._handle_proposals()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_trust_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_FakeRuntime())
            await cli.start()

            await cli._handle_trust()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_watchers_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await cli._handle_watchers()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_help_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await cli._handle_help()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Display helpers
# ============================================================================

class TestDisplayHelpers:
    """Display helper methods work correctly."""

    def test_print_banner(self) -> None:
        """Banner prints without error."""
        cli = CLIInterface(bus=EventBus())
        cli._print_banner()

    def test_print_agent_plain(self) -> None:
        CLIInterface._print_agent("Hello world")

    def test_print_agent_bold(self) -> None:
        CLIInterface._print_agent("This is **bold** text")

    def test_print_agent_code_block(self) -> None:
        CLIInterface._print_agent("```python\nprint('hi')\n```")

    def test_print_agent_inline_code(self) -> None:
        CLIInterface._print_agent("Use `print()` to output")

    def test_print_agent_list_items(self) -> None:
        CLIInterface._print_agent("- item 1\n* item 2\n- item 3")

    def test_print_system(self) -> None:
        CLIInterface._print_system("System message")


# ============================================================================
# Events — ApprovalResponse
# ============================================================================

class TestApprovalResponseEvent:
    """ApprovalResponse event model."""

    def test_approval_response_fields(self) -> None:
        resp = ApprovalResponse(
            request_id="r1",
            approved=True,
            responder="cli",
        )
        assert resp.event_type == "approval_response"
        assert resp.request_id == "r1"
        assert resp.approved is True
        assert resp.responder == "cli"

    def test_approval_response_defaults(self) -> None:
        resp = ApprovalResponse(request_id="r2", approved=False)
        assert resp.responder == "cli"
        assert resp.source == "system"

    def test_approval_response_in_all(self) -> None:
        from evion.core import events
        assert "ApprovalResponse" in events.__all__

    def test_approval_response_frozen(self) -> None:
        resp = ApprovalResponse(request_id="r3", approved=True)
        with pytest.raises(Exception):
            resp.approved = False


# ============================================================================
# Module exports
# ============================================================================

class TestModuleExports:
    """Module exports are correct."""

    def test_interface_init_exports(self) -> None:
        from evion.interface import CLIInterface as Imported
        assert Imported is CLIInterface

    def test_interface_all(self) -> None:
        import evion.interface
        assert "CLIInterface" in evion.interface.__all__

    def test_cli_all(self) -> None:
        import evion.interface.cli
        assert "CLIInterface" in evion.interface.cli.__all__


# ============================================================================
# Runtime integration
# ============================================================================

class TestRuntimeIntegration:
    """CLI is wired into the runtime."""

    def test_runtime_has_cli_property(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert isinstance(type(r).cli, property)

    def test_cli_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        with pytest.raises(RuntimeError, match="CLI not created"):
            _ = r.cli

    def test_runtime_imports_cli(self) -> None:
        """Runtime imports CLIInterface."""
        import evion.core.runtime as rt_mod
        assert hasattr(rt_mod, "CLIInterface")


# ============================================================================
# System event handler
# ============================================================================

class TestSystemEventHandler:
    """System events are handled."""

    def test_startup_event_displayed(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(SystemEvent(
                source="runtime",
                system_type="startup",
                details="Evion started",
            ))
            await asyncio.sleep(0.1)

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_non_lifecycle_event_ignored(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # "error" type should be silently ignored
            await bus.publish(SystemEvent(
                source="runtime",
                system_type="error",
                details="Some error",
            ))
            await asyncio.sleep(0.1)
            # Should not crash

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Edge cases
# ============================================================================

class TestEdgeCases:
    """Edge cases and boundary conditions."""

    def test_double_start(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            subs1 = len(cli._sub_ids)
            # Starting again should still work (adds more subs)
            await cli.start()
            assert cli.running is True
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_stop_without_start(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            cli = CLIInterface(bus=bus)
            # Stop without start — should not crash
            await cli.stop()
            assert cli.running is False
        asyncio.run(_test())

    def test_process_pending_approvals_empty_queue(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Empty queue — should be a no-op
            await cli._process_pending_approvals()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_process_pending_skips_removed(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            request = ApprovalRequest(
                source="gate",
                request_id="skip-1",
                tool_name="test",
                risk_level="low",
                category="system",
            )
            # Put in queue but not in pending dict
            await cli._approval_queue.put(request)

            # Should skip since not in _pending_approvals
            await cli._process_pending_approvals()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_notification_with_missing_urgency(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Urgency defaults to "normal" in the event
            await cli._on_notification(Notification(
                source="test",
                title="Test",
                body="Body",
            ))

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_read_input_none_without_session(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            cli = CLIInterface(bus=bus)
            cli._session = None
            result = await cli._read_input()
            assert result is None
        asyncio.run(_test())
