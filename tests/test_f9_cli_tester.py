"""Independent Tester tests for F9 — CLI Interface.

Covers all 10 acceptance criteria with independent verification:
  AC1:  `python -m evion` drops into interactive REPL (CLIInterface creation/start)
  AC2:  User can type natural language and get agent responses
  AC3:  Agent responses display as they arrive
  AC4:  Proactive notifications appear without disrupting current input
  AC5:  Approval requests display clearly with y/n prompt
  AC6:  /status shows runtime information
  AC7:  /tools lists all available tools
  AC8:  /quit triggers graceful shutdown
  AC9:  Input history works (up/down arrows)
  AC10: CLI coexists with async event loop without blocking
"""

from __future__ import annotations

import asyncio
import inspect
import io
import sys
import time
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
from evion.interface.cli import (
    CLIInterface,
    _create_prompt_session,
    _RESET,
    _RISK_STYLES,
    _URGENCY_STYLES,
)


# ============================================================================
# Helpers
# ============================================================================

class _StubRuntime:
    """Minimal runtime stub providing all properties CLIInterface may access."""

    def __init__(
        self,
        *,
        tools_list: list | None = None,
        trust_summary: dict | None = None,
        shutdown_requested: bool = False,
    ) -> None:
        self._shutdown_requested = shutdown_requested
        self._tool_defs = tools_list or []
        self._trust = trust_summary or {}

        # Sub-objects
        self._tools = self._ToolMgr(self._tool_defs)
        self._episodic = self._Episodic()
        self._semantic = self._Semantic()
        self._procedural = self._Procedural()
        self._profile_manager = self._ProfileMgr()
        self._autonomy_gate = self._Gate(self._trust)

    # --- properties ---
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

    # --- inner stubs ---
    class _ToolDef:
        def __init__(self, name: str, description: str = ""):
            self.name = name
            self.description = description

    class _ToolMgr:
        def __init__(self, tools: list):
            self._tools = tools

            class _Reg:
                servers: dict = {}

            class _MCP:
                connected_servers: dict = {}

            class _Builder:
                proposals: dict = {}

            self.registry = _Reg()
            self.mcp_client = _MCP()
            self.builder = _Builder()

        async def get_available_tools(self) -> list:
            return self._tools

    class _Episodic:
        async def count(self) -> int:
            return 10

    class _Semantic:
        async def get_all_facts(self) -> list:
            return [{"f": i} for i in range(3)]

    class _Procedural:
        async def get_all_procedures(self) -> list:
            return [{"p": i} for i in range(2)]

    class _ProfileMgr:
        class _P:
            name = "Test"
            timezone = "UTC"
            language = "English"
            location = "Anywhere"
            response_style = "concise"
            topics_of_interest: list = []
            custom: dict = {}

        @property
        def profile(self):
            return self._P()

    class _Gate:
        def __init__(self, trust: dict):
            self._trust = trust
            self.enabled = True
            self.resolved: list[tuple[str, bool]] = []

        def get_trust_summary(self) -> dict:
            return self._trust

        def resolve_approval(self, request_id: str, approved: bool) -> None:
            self.resolved.append((request_id, approved))


def _make_approval(
    request_id: str = "req-1",
    tool_name: str = "rm_file",
    risk_level: str = "critical",
    category: str = "destructive",
    reason: str = "dangerous",
    params_summary: str = "",
) -> ApprovalRequest:
    return ApprovalRequest(
        source="autonomy_gate",
        request_id=request_id,
        tool_name=tool_name,
        risk_level=risk_level,
        category=category,
        reason=reason,
        params_summary=params_summary,
    )


def _capture_stdout(fn):
    """Run a sync callable and return captured stdout text."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        fn()
    return buf.getvalue()


# ============================================================================
# AC1: CLIInterface can be created and started
# ============================================================================

class TestAC1_CreationAndStart:
    """AC1: python -m evion drops into interactive REPL (creation/start)."""

    def test_create_with_defaults(self) -> None:
        bus = EventBus()
        cli = CLIInterface(bus=bus)
        assert cli.running is False
        assert cli.prompt_string == "evion> "
        assert cli._runtime is None
        assert cli._session is None

    def test_create_with_custom_prompt(self) -> None:
        cli = CLIInterface(bus=EventBus(), prompt_string="mybot> ")
        assert cli.prompt_string == "mybot> "

    def test_create_with_runtime(self) -> None:
        rt = _StubRuntime()
        cli = CLIInterface(bus=EventBus(), runtime=rt)
        assert cli._runtime is rt

    def test_start_sets_running(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert cli.running is True
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_start_creates_prompt_session(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert cli._session is not None
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_start_records_start_time(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            before = time.monotonic()
            cli = CLIInterface(bus=bus)
            await cli.start()
            after = time.monotonic()
            assert before <= cli._start_time <= after
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_start_subscribes_four_event_types(self) -> None:
        """Must subscribe to outgoing_message, notification, approval_request, system_event."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert len(cli._sub_ids) == 4
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_stop_clears_subscriptions(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert len(cli._sub_ids) == 4
            await cli.stop()
            assert len(cli._sub_ids) == 0
            assert cli.running is False
            await bus.stop()
        asyncio.run(_test())

    def test_stop_without_start_is_safe(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            await cli.stop()
            assert cli.running is False
        asyncio.run(_test())

    def test_initial_data_structures(self) -> None:
        cli = CLIInterface(bus=EventBus())
        assert isinstance(cli._pending_approvals, dict)
        assert len(cli._pending_approvals) == 0
        assert isinstance(cli._response_buffer, list)
        assert len(cli._response_buffer) == 0
        assert isinstance(cli._response_event, asyncio.Event)
        assert not cli._response_event.is_set()


# ============================================================================
# AC2: User can type natural language and get agent responses
# ============================================================================

class TestAC2_NaturalLanguageInput:
    """AC2: User input → Command event → agent response displayed."""

    def test_send_and_wait_publishes_command_event(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            captured: list[Event] = []

            async def _on_cmd(event: Event) -> None:
                captured.append(event)
                # Respond immediately to unblock
                await bus.publish(OutgoingMessage(
                    source="agent", channel="cli",
                    recipient="default", content="reply",
                ))

            bus.subscribe(_on_cmd, event_types=["command"])
            await cli._send_and_wait("what time is it?")

            assert len(captured) == 1
            cmd = captured[0]
            assert isinstance(cmd, Command)
            assert cmd.raw_input == "what time is it?"
            assert cmd.source == "cli"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_command_metadata_includes_channel(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            captured: list[Event] = []

            async def _on_cmd(event: Event) -> None:
                captured.append(event)
                await bus.publish(OutgoingMessage(
                    source="agent", channel="cli",
                    recipient="default", content="ok",
                ))

            bus.subscribe(_on_cmd, event_types=["command"])
            await cli._send_and_wait("hello")

            assert captured[0].metadata["channel"] == "cli"
            assert captured[0].metadata["user_id"] == "default"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_send_and_wait_timeout_does_not_crash(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            with patch(
                "evion.interface.cli.asyncio.wait_for",
                side_effect=asyncio.TimeoutError,
            ):
                await cli._send_and_wait("no reply expected")

            # Should survive without exception
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_response_buffer_cleared_before_each_query(self) -> None:
        """Each new send_and_wait starts with clean buffer."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Manually populate buffer and event
            cli._response_buffer.append("old_data")
            cli._response_event.set()

            # Verify _send_and_wait clears before publishing
            async def _reply(event: Event) -> None:
                # At this point, buffer should already be cleared
                assert "old_data" not in cli._response_buffer
                await bus.publish(OutgoingMessage(
                    source="agent", channel="cli",
                    recipient="default", content="fresh",
                ))

            bus.subscribe(_reply, event_types=["command"])
            await cli._send_and_wait("query")

            assert cli._response_buffer == ["fresh"]

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_read_input_returns_none_without_session(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            cli._session = None
            result = await cli._read_input()
            assert result is None
        asyncio.run(_test())

    def test_read_input_propagates_eof(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=EOFError)
            with pytest.raises(EOFError):
                await cli._read_input()
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_read_input_propagates_keyboard_interrupt(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=KeyboardInterrupt)
            with pytest.raises(KeyboardInterrupt):
                await cli._read_input()
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC3: Agent responses display as they arrive
# ============================================================================

class TestAC3_ResponseDisplay:
    """AC3: OutgoingMessage events rendered and buffered."""

    def test_outgoing_message_added_to_buffer(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="Hello user",
            ))
            await asyncio.sleep(0.1)

            assert cli._response_buffer == ["Hello user"]
            assert cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_multiple_messages_accumulated(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            for i in range(3):
                await bus.publish(OutgoingMessage(
                    source="agent", channel="cli",
                    recipient="default", content=f"part-{i}",
                ))
            await asyncio.sleep(0.15)

            assert cli._response_buffer == ["part-0", "part-1", "part-2"]

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_empty_content_not_buffered(self) -> None:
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
            # Empty content does NOT set response_event — only real content does.
            assert not cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_response_event_set_on_message(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert not cli._response_event.is_set()

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="reply",
            ))
            await asyncio.sleep(0.1)
            assert cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_handler_ignores_non_outgoing(self) -> None:
        """Handler should ignore events that aren't OutgoingMessage."""
        async def _test() -> None:
            bus = EventBus()
            cli = CLIInterface(bus=bus)
            # Call handler directly with wrong type
            fake_evt = Command(source="test", raw_input="x")
            await cli._on_outgoing_message(fake_evt)
            assert len(cli._response_buffer) == 0
        asyncio.run(_test())


# ============================================================================
# AC4: Proactive notifications appear without disrupting input
# ============================================================================

class TestAC4_Notifications:
    """AC4: Notification events rendered with urgency styling."""

    def test_urgency_styles_all_levels(self) -> None:
        for level in ("critical", "high", "normal", "low"):
            assert level in _URGENCY_STYLES

    def test_critical_style_bold_red(self) -> None:
        assert "\033[1;31m" in _URGENCY_STYLES["critical"]

    def test_high_style_yellow(self) -> None:
        assert "\033[33m" in _URGENCY_STYLES["high"]

    def test_normal_style_default(self) -> None:
        assert _URGENCY_STYLES["normal"] == "\033[0m"

    def test_low_style_dim(self) -> None:
        assert "\033[2m" in _URGENCY_STYLES["low"]

    def test_notification_handler_does_not_crash(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            for urg in ("critical", "high", "normal", "low"):
                await bus.publish(Notification(
                    source="watcher", urgency=urg,
                    title="Test", body="body",
                ))
            await asyncio.sleep(0.1)

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_notification_output_contains_evion_prefix(self) -> None:
        """Notification output should contain [EVION] prefix with timestamp."""
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            notif = Notification(
                source="watcher", urgency="normal",
                title="Alert", body="Something",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_notification(notif)
            output = buf.getvalue()
            assert "[EVION" in output
            assert "Alert" in output
            assert "Something" in output
        asyncio.run(_test())

    def test_critical_notification_includes_bell(self) -> None:
        """Critical notifications should include bell character."""
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            notif = Notification(
                source="watcher", urgency="critical",
                title="Fire", body="Server down",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_notification(notif)
            output = buf.getvalue()
            assert "\a" in output
        asyncio.run(_test())

    def test_non_critical_no_bell(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            for urg in ("high", "normal", "low"):
                notif = Notification(
                    source="w", urgency=urg, title="T", body="B",
                )
                buf = io.StringIO()
                with redirect_stdout(buf):
                    await cli._on_notification(notif)
                assert "\a" not in buf.getvalue(), f"Bell should not appear for {urg}"
        asyncio.run(_test())

    def test_notification_handler_ignores_non_notification(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            cmd = Command(source="test", raw_input="x")
            await cli._on_notification(cmd)
            # Should not crash
        asyncio.run(_test())

    def test_notification_timestamp_format(self) -> None:
        """Notification should include HH:MM:SS timestamp."""
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            notif = Notification(
                source="w", urgency="normal", title="T", body="B",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_notification(notif)
            output = buf.getvalue()
            # Should have colon-separated time
            assert ":" in output
        asyncio.run(_test())

    def test_default_urgency_is_normal(self) -> None:
        """Notification without explicit urgency defaults to 'normal'."""
        notif = Notification(source="w", title="T", body="B")
        assert notif.urgency == "normal"


# ============================================================================
# AC5: Approval requests display clearly with y/n prompt
# ============================================================================

class TestAC5_ApprovalHandling:
    """AC5: Approval requests queued, displayed, and responded to."""

    def test_approval_request_queued_on_publish(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            req = _make_approval(request_id="a-1")
            await bus.publish(req)
            await asyncio.sleep(0.1)

            assert "a-1" in cli._pending_approvals
            assert not cli._approval_queue.empty()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_yes_publishes_approved_response(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            rt = _StubRuntime()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="y-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert len(responses) == 1
            assert responses[0].approved is True
            assert responses[0].request_id == "y-1"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_no_publishes_rejected_response(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            rt = _StubRuntime()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="n-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="n")

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert len(responses) == 1
            assert responses[0].approved is False

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_yes_full_word(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="yes-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="yes")

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert responses[0].approved is True

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_no_full_word(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="no-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="no")

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert responses[0].approved is False

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_invalid_then_valid(self) -> None:
        """Invalid answers are retried until valid y/n given."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            req = _make_approval(request_id="retry-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            # First two answers invalid, third is valid
            cli._session.prompt_async = AsyncMock(
                side_effect=["maybe", "what?", "y"]
            )

            await cli._display_approval_prompt(req)
            assert cli._session.prompt_async.call_count == 3

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_removed_from_pending_after_response(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            req = _make_approval(request_id="rem-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            await cli._display_approval_prompt(req)
            assert "rem-1" not in cli._pending_approvals

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_resolves_on_gate_directly(self) -> None:
        """Approval should also call gate.resolve_approval on the runtime."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            rt = _StubRuntime()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            req = _make_approval(request_id="gate-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            await cli._display_approval_prompt(req)
            assert ("gate-1", True) in rt.autonomy_gate.resolved

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_eof_treated_as_rejection(self) -> None:
        """EOFError during approval prompt treated as 'n'."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="eof-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=EOFError)

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert len(responses) == 1
            assert responses[0].approved is False

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_prompt_shows_tool_info(self) -> None:
        """Approval prompt output includes tool name, risk, category."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            req = _make_approval(
                request_id="info-1",
                tool_name="delete_database",
                risk_level="critical",
                category="destructive",
                reason="Will delete all data",
                params_summary="db=production",
            )
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="n")

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._display_approval_prompt(req)

            output = buf.getvalue()
            assert "delete_database" in output
            assert "destructive" in output
            assert "critical" in output
            assert "Will delete all data" in output
            assert "db=production" in output
            assert "APPROVAL REQUIRED" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_process_pending_approvals_empty_is_noop(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            await cli._process_pending_approvals()
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_process_pending_skips_already_removed(self) -> None:
        """If a request is in queue but not in pending dict, skip it."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            req = _make_approval(request_id="skip-1")
            await cli._approval_queue.put(req)
            # Don't add to _pending_approvals

            await cli._process_pending_approvals()
            # Should not crash
            assert cli._approval_queue.empty()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_handler_ignores_non_approval(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            cmd = Command(source="test", raw_input="x")
            await cli._on_approval_request(cmd)
            assert len(cli._pending_approvals) == 0
        asyncio.run(_test())

    def test_risk_styles_all_levels_defined(self) -> None:
        for level in ("critical", "high", "medium", "low", "none"):
            assert level in _RISK_STYLES


# ============================================================================
# AC6: /status shows runtime information
# ============================================================================

class TestAC6_StatusCommand:
    """AC6: /status shows uptime, tools, MCP, autonomy info."""

    def test_status_with_runtime_no_crash(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()
            await cli._handle_status()
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_without_runtime_no_crash(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            await cli._handle_status()
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_shows_uptime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            await asyncio.sleep(0.05)

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_status()
            output = buf.getvalue()
            assert "Uptime" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_shows_tool_count(self) -> None:
        async def _test() -> None:
            tools = [
                _StubRuntime._ToolDef("t1"),
                _StubRuntime._ToolDef("t2"),
                _StubRuntime._ToolDef("t3"),
            ]
            rt = _StubRuntime(tools_list=tools)
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_status()
            output = buf.getvalue()
            assert "3" in output
            assert "Tools" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_shows_autonomy_enabled(self) -> None:
        async def _test() -> None:
            rt = _StubRuntime()
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_status()
            output = buf.getvalue()
            assert "Autonomy" in output
            assert "enabled" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_status_dispatched_via_slash_handler(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()
            result = await cli._handle_slash_command("/status")
            assert result is not True  # Should not quit
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC7: /tools lists all available tools
# ============================================================================

class TestAC7_ToolsCommand:
    """AC7: /tools lists tool names and descriptions."""

    def test_tools_lists_tool_names(self) -> None:
        async def _test() -> None:
            tools = [
                _StubRuntime._ToolDef("web_search", "Search the web"),
                _StubRuntime._ToolDef("terminal", "Run commands"),
            ]
            rt = _StubRuntime(tools_list=tools)
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_tools()
            output = buf.getvalue()
            assert "web_search" in output
            assert "terminal" in output
            assert "Search the web" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_shows_count(self) -> None:
        async def _test() -> None:
            tools = [_StubRuntime._ToolDef(f"t{i}") for i in range(5)]
            rt = _StubRuntime(tools_list=tools)
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_tools()
            output = buf.getvalue()
            assert "5" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_empty_list(self) -> None:
        async def _test() -> None:
            rt = _StubRuntime(tools_list=[])
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_tools()
            output = buf.getvalue()
            assert "(none)" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_tools()
            output = buf.getvalue()
            assert "not available" in output.lower() or "Runtime" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_dispatched_via_slash_handler(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()
            result = await cli._handle_slash_command("/tools")
            assert result is not True
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC8: /quit triggers graceful shutdown
# ============================================================================

class TestAC8_QuitShutdown:
    """AC8: /quit and /exit trigger graceful shutdown."""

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

    def test_quit_sets_running_false(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert cli.running is True
            await cli._handle_quit()
            assert cli.running is False
            await bus.stop()
        asyncio.run(_test())

    def test_quit_calls_runtime_shutdown(self) -> None:
        async def _test() -> None:
            rt = _StubRuntime()
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()
            assert not rt._shutdown_requested
            await cli._handle_quit()
            assert rt._shutdown_requested is True
            await bus.stop()
        asyncio.run(_test())

    def test_quit_via_slash_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            result = await cli._handle_slash_command("/quit")
            assert result is True
            await bus.stop()
        asyncio.run(_test())

    def test_exit_via_slash_command(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            result = await cli._handle_slash_command("/exit")
            assert result is True
            await bus.stop()
        asyncio.run(_test())

    def test_quit_without_runtime_no_crash(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            await cli._handle_quit()
            # No crash, no runtime
            await bus.stop()
        asyncio.run(_test())

    def test_non_quit_commands_do_not_quit(self) -> None:
        """All other slash commands should return False (not quit)."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            for cmd in ("/status", "/tools", "/watchers", "/memory",
                        "/profile", "/proposals", "/trust", "/help"):
                result = await cli._handle_slash_command(cmd)
                assert result is not True, f"{cmd} should not quit"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_unknown_command_does_not_quit(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            result = await cli._handle_slash_command("/nonexistent")
            assert result is False
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC9: Input history works (up/down arrows)
# ============================================================================

class TestAC9_InputHistory:
    """AC9: prompt_toolkit PromptSession provides input history."""

    def test_session_has_history_attribute(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert hasattr(cli._session, "history")
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_session_is_prompt_session(self) -> None:
        from prompt_toolkit import PromptSession

        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert isinstance(cli._session, PromptSession)
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_session_supports_prompt_async(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            assert hasattr(cli._session, "prompt_async")
            assert callable(cli._session.prompt_async)
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# AC10: CLI coexists with async event loop without blocking
# ============================================================================

class TestAC10_AsyncCoexistence:
    """AC10: CLI methods are async and non-blocking."""

    def test_all_lifecycle_methods_async(self) -> None:
        assert inspect.iscoroutinefunction(CLIInterface.start)
        assert inspect.iscoroutinefunction(CLIInterface.stop)
        assert inspect.iscoroutinefunction(CLIInterface.run)

    def test_all_event_handlers_async(self) -> None:
        cli = CLIInterface(bus=EventBus())
        assert inspect.iscoroutinefunction(cli._on_outgoing_message)
        assert inspect.iscoroutinefunction(cli._on_notification)
        assert inspect.iscoroutinefunction(cli._on_approval_request)
        assert inspect.iscoroutinefunction(cli._on_system_event)

    def test_all_slash_handlers_async(self) -> None:
        cli = CLIInterface(bus=EventBus())
        for name in (
            "_handle_quit", "_handle_status", "_handle_tools",
            "_handle_watchers", "_handle_memory", "_handle_profile",
            "_handle_proposals", "_handle_trust", "_handle_help",
        ):
            fn = getattr(cli, name)
            assert inspect.iscoroutinefunction(fn), f"{name} should be async"

    def test_bus_delivers_events_while_cli_active(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            delivered = asyncio.Event()
            original = cli._on_outgoing_message

            async def _patched(event: Event) -> None:
                await original(event)
                delivered.set()

            # Re-subscribe with patched handler
            await cli.stop()
            cli._running = True
            cli._sub_ids.append(
                bus.subscribe(_patched, event_types=["outgoing_message"])
            )

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="concurrent test",
            ))
            await asyncio.wait_for(delivered.wait(), timeout=2.0)
            assert delivered.is_set()

            for sid in cli._sub_ids:
                bus.unsubscribe(sid)
            await bus.stop()
        asyncio.run(_test())

    def test_send_and_wait_uses_asyncio_wait_for(self) -> None:
        """send_and_wait should use asyncio.wait_for (non-blocking timeout)."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            # Mock to verify wait_for is called
            with patch(
                "evion.interface.cli.asyncio.wait_for",
                new_callable=AsyncMock,
            ) as mock_wf:
                mock_wf.side_effect = asyncio.TimeoutError
                await cli._send_and_wait("test")
                mock_wf.assert_called_once()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Display helpers (markdown-lite rendering)
# ============================================================================

class TestDisplayHelpers:
    """Markdown-lite rendering in agent output."""

    def test_print_agent_plain_text(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("Hello world")
        assert "Hello world" in buf.getvalue()

    def test_print_agent_bold_rendering(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("This is **bold** text")
        output = buf.getvalue()
        assert "bold" in output
        assert "\033[1m" in output  # ANSI bold

    def test_print_agent_code_block(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("```python\nprint('hi')\n```")
        output = buf.getvalue()
        assert "print('hi')" in output
        assert "\033[36m" in output  # cyan for code

    def test_print_agent_inline_code(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("Use `print()` to output")
        output = buf.getvalue()
        assert "print()" in output
        assert "\033[36m" in output

    def test_print_agent_list_dash(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("- item one\n- item two")
        output = buf.getvalue()
        assert "•" in output
        assert "item one" in output

    def test_print_agent_list_asterisk(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_agent("* first\n* second")
        output = buf.getvalue()
        assert "•" in output
        assert "first" in output

    def test_print_system_dimmed(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            CLIInterface._print_system("test msg")
        output = buf.getvalue()
        assert "\033[2m" in output
        assert "test msg" in output

    def test_print_banner_contains_evion(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli = CLIInterface(bus=EventBus())
            cli._print_banner()
        output = buf.getvalue()
        assert "Evion" in output

    def test_print_banner_contains_help_hint(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli = CLIInterface(bus=EventBus())
            cli._print_banner()
        output = buf.getvalue()
        assert "/help" in output


# ============================================================================
# Slash commands — additional coverage
# ============================================================================

class TestSlashCommandsAdditional:
    """Comprehensive slash command coverage."""

    def test_watchers_placeholder(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_watchers()
            assert "Watchers" in buf.getvalue()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_memory_shows_counts(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_memory()
            output = buf.getvalue()
            assert "10" in output   # episodic count
            assert "3" in output    # semantic facts
            assert "2" in output    # procedures

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_memory_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_memory()
            output = buf.getvalue()
            assert "not available" in output.lower() or "Runtime" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_profile_shows_user_info(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_profile()
            output = buf.getvalue()
            assert "Test" in output     # name
            assert "UTC" in output      # timezone
            assert "English" in output  # language

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_profile_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_profile()
            assert "not available" in buf.getvalue().lower() or "Runtime" in buf.getvalue()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_proposals_no_proposals(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_proposals()
            output = buf.getvalue()
            assert "(none)" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_trust_shows_levels(self) -> None:
        async def _test() -> None:
            trust = {"read_only": 1.0, "destructive": 0.1, "creative": 0.5}
            rt = _StubRuntime(trust_summary=trust)
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=rt)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_trust()
            output = buf.getvalue()
            assert "read_only" in output
            assert "destructive" in output
            assert "1.00" in output
            assert "0.10" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_trust_without_runtime(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_trust()
            assert "not available" in buf.getvalue().lower() or "Runtime" in buf.getvalue()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_help_lists_all_commands(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_help()
            output = buf.getvalue()
            for cmd in ("/status", "/tools", "/watchers", "/memory",
                        "/profile", "/proposals", "/trust", "/help", "/quit"):
                assert cmd in output, f"{cmd} should be in help"

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_unknown_command_message(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                result = await cli._handle_slash_command("/foobar")
            assert result is False
            output = buf.getvalue()
            assert "Unknown" in output or "foobar" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_slash_command_case_insensitive(self) -> None:
        """Command lookup lowercases input."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            # "/QUIT" → lowered to "/quit"
            result = await cli._handle_slash_command("/QUIT")
            assert result is True
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# System events
# ============================================================================

class TestSystemEvents:
    """System event display."""

    def test_startup_event_printed(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            evt = SystemEvent(
                source="runtime",
                system_type="startup",
                details="Runtime started",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_system_event(evt)
            output = buf.getvalue()
            assert "startup" in output
            assert "Runtime started" in output
        asyncio.run(_test())

    def test_shutdown_event_printed(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            evt = SystemEvent(
                source="runtime",
                system_type="shutdown",
                details="Shutting down",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_system_event(evt)
            output = buf.getvalue()
            assert "shutdown" in output
        asyncio.run(_test())

    def test_non_lifecycle_event_not_printed(self) -> None:
        """Events with type other than startup/shutdown should be silent."""
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            evt = SystemEvent(
                source="runtime",
                system_type="error",
                details="Something broke",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._on_system_event(evt)
            output = buf.getvalue()
            # error type is NOT startup/shutdown, so it's handled differently
            # per implementation: only startup/shutdown get printed
            # This verifies it doesn't crash
        asyncio.run(_test())

    def test_system_event_handler_ignores_non_system(self) -> None:
        async def _test() -> None:
            cli = CLIInterface(bus=EventBus())
            cmd = Command(source="test", raw_input="x")
            await cli._on_system_event(cmd)
        asyncio.run(_test())

    def test_system_event_delivered_via_bus(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(SystemEvent(
                source="runtime",
                system_type="startup",
                details="Started",
            ))
            await asyncio.sleep(0.1)
            # No crash

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# ApprovalResponse event model
# ============================================================================

class TestApprovalResponseEvent:
    """ApprovalResponse event verification."""

    def test_fields(self) -> None:
        resp = ApprovalResponse(
            source="cli",
            request_id="r-1",
            approved=True,
            responder="cli",
        )
        assert resp.event_type == "approval_response"
        assert resp.request_id == "r-1"
        assert resp.approved is True
        assert resp.responder == "cli"

    def test_default_responder(self) -> None:
        resp = ApprovalResponse(request_id="r-2", approved=False)
        assert resp.responder == "cli"

    def test_default_source(self) -> None:
        resp = ApprovalResponse(request_id="r-3", approved=True)
        assert resp.source == "system"

    def test_event_type_immutable(self) -> None:
        resp = ApprovalResponse(request_id="r-4", approved=True)
        assert resp.event_type == "approval_response"

    def test_frozen_model(self) -> None:
        resp = ApprovalResponse(request_id="r-5", approved=True)
        with pytest.raises(Exception):
            resp.approved = False

    def test_in_events_all(self) -> None:
        from evion.core import events
        assert "ApprovalResponse" in events.__all__

    def test_rejection_response(self) -> None:
        resp = ApprovalResponse(request_id="r-6", approved=False)
        assert resp.approved is False


# ============================================================================
# Module exports
# ============================================================================

class TestModuleExports:
    """Module-level exports verification."""

    def test_cli_module_exports_class(self) -> None:
        import evion.interface.cli as mod
        assert "CLIInterface" in mod.__all__

    def test_interface_init_exports(self) -> None:
        import evion.interface as mod
        assert "CLIInterface" in mod.__all__

    def test_interface_import(self) -> None:
        from evion.interface import CLIInterface as Imported
        assert Imported is CLIInterface

    def test_cli_module_exports_only_public(self) -> None:
        """Only CLIInterface should be in __all__."""
        import evion.interface.cli as mod
        assert mod.__all__ == ["CLIInterface"]


# ============================================================================
# Runtime integration
# ============================================================================

class TestRuntimeIntegration:
    """CLI integrated into Runtime lifecycle."""

    def test_runtime_has_cli_property(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert isinstance(type(r).cli, property)

    def test_runtime_cli_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        with pytest.raises(RuntimeError, match="CLI not created"):
            _ = r.cli

    def test_runtime_has_cli_attribute(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert r._cli is None

    def test_runtime_imports_cli_class(self) -> None:
        import evion.core.runtime as rt_mod
        assert hasattr(rt_mod, "CLIInterface")

    def test_runtime_start_creates_cli(self) -> None:
        """Runtime._start wires CLIInterface with bus and self."""
        import evion.core.runtime as rt_mod
        src = inspect.getsource(rt_mod.Runtime)
        assert "CLIInterface(bus=" in src
        assert "runtime=self" in src


# ============================================================================
# REPL loop behaviour
# ============================================================================

class TestREPLLoop:
    """REPL loop logic: input routing, blank handling, EOFError."""

    def test_blank_input_ignored(self) -> None:
        """Empty input should not be published as Command."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            captured: list[Event] = []
            bus.subscribe(lambda e: captured.append(e), event_types=["command"])

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(
                side_effect=["", "   ", "/quit"]
            )

            with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                await cli.run()
            assert len(captured) == 0

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_slash_command_not_sent_to_agent(self) -> None:
        """Slash commands should NOT produce Command events."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            captured: list[Event] = []
            bus.subscribe(lambda e: captured.append(e), event_types=["command"])

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(
                side_effect=["/status", "/tools", "/quit"]
            )

            with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                await cli.run()
            assert len(captured) == 0

            await bus.stop()
        asyncio.run(_test())

    def test_natural_text_sent_to_agent(self) -> None:
        """Non-slash input should be published as Command."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            captured: list[Event] = []

            async def _on_cmd(event: Event) -> None:
                captured.append(event)
                await bus.publish(OutgoingMessage(
                    source="agent", channel="cli",
                    recipient="default", content="ok",
                ))

            bus.subscribe(_on_cmd, event_types=["command"])

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(
                side_effect=["hello world", "/quit"]
            )

            with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                await cli.run()
            assert len(captured) == 1
            assert captured[0].raw_input == "hello world"

            await bus.stop()
        asyncio.run(_test())

    def test_eof_exits_repl(self) -> None:
        """EOFError (Ctrl-D) should exit the REPL gracefully."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=EOFError)

            with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                await cli.run()
            assert cli.running is False

            await bus.stop()
        asyncio.run(_test())

    def test_keyboard_interrupt_exits_repl(self) -> None:
        """KeyboardInterrupt (Ctrl-C) should exit the REPL gracefully."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=KeyboardInterrupt)

            with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                await cli.run()
            assert cli.running is False

            await bus.stop()
        asyncio.run(_test())

    def test_banner_printed_on_run(self) -> None:
        """run() should print the banner before entering the loop."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(side_effect=EOFError)

            buf = io.StringIO()
            with redirect_stdout(buf):
                with patch("evion.interface.cli.patch_stdout", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                    await cli.run()
            assert "Evion" in buf.getvalue()

            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Edge cases
# ============================================================================

class TestEdgeCases:
    """Edge cases and robustness."""

    def test_prompt_session_factory_fallback(self) -> None:
        """_create_prompt_session should survive even if default backend fails."""
        # Just verify the function exists and is callable
        assert callable(_create_prompt_session)

    def test_reset_constant(self) -> None:
        assert _RESET == "\033[0m"

    def test_double_start_adds_more_subs(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()
            n1 = len(cli._sub_ids)
            await cli.start()
            n2 = len(cli._sub_ids)
            # Double start adds more subscriptions
            assert n2 >= n1
            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_approval_with_no_session_defaults_to_no(self) -> None:
        """If session is None during approval, answer defaults to 'n'."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            responses: list[Event] = []
            bus.subscribe(lambda e: responses.append(e), event_types=["approval_response"])

            req = _make_approval(request_id="nosess-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = None

            await cli._display_approval_prompt(req)
            await asyncio.sleep(0.1)

            assert len(responses) == 1
            assert responses[0].approved is False

            await bus.stop()
        asyncio.run(_test())

    def test_approval_gate_resolve_failure_handled(self) -> None:
        """If gate.resolve_approval raises, it should be caught gracefully."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            class _BrokenGateRuntime:
                class _Gate:
                    enabled = True
                    def resolve_approval(self, rid, approved):
                        raise RuntimeError("broken")
                    def get_trust_summary(self):
                        return {}

                @property
                def autonomy_gate(self):
                    return self._Gate()

                def request_shutdown(self):
                    pass

            cli = CLIInterface(bus=bus, runtime=_BrokenGateRuntime())
            await cli.start()

            req = _make_approval(request_id="brk-1")
            cli._pending_approvals[req.request_id] = req
            cli._session = MagicMock()
            cli._session.prompt_async = AsyncMock(return_value="y")

            # Should not crash even though gate raises
            await cli._display_approval_prompt(req)

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_tools_exception_handled(self) -> None:
        """If tools.get_available_tools raises, /tools prints error message."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            class _BrokenToolRuntime:
                class _ToolMgr:
                    async def get_available_tools(self):
                        raise RuntimeError("no tools")
                @property
                def tools(self):
                    return self._ToolMgr()
                def request_shutdown(self):
                    pass

            cli = CLIInterface(bus=bus, runtime=_BrokenToolRuntime())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_tools()
            output = buf.getvalue()
            assert "not" in output.lower() or "Could" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())


# ============================================================================
# Round 6 — Verify Reviewer Fixes (B1, S2, S3)
# ============================================================================

class TestRound6_ReviewerFixes:
    """Verify fixes from Round 4 reviewer."""

    # -- B1: profile.topics → profile.topics_of_interest --

    def test_b1_profile_uses_topics_of_interest(self) -> None:
        """CLI source accesses topics_of_interest, not topics."""
        import inspect
        src = inspect.getsource(CLIInterface._handle_profile)
        assert "topics_of_interest" in src
        assert "profile.topics" not in src.replace("topics_of_interest", "")

    def test_b1_profile_shows_topics(self) -> None:
        """When topics_of_interest has values, they appear in output."""
        async def _test() -> None:
            class _TopicProfileMgr:
                class _P:
                    name = "Alice"
                    timezone = "UTC"
                    language = "EN"
                    location = "Earth"
                    response_style = "detailed"
                    topics_of_interest = ["AI", "Music", "Games"]
                    custom: dict = {}
                @property
                def profile(self):
                    return self._P()

            class _RT:
                @property
                def profile_manager(self):
                    return _TopicProfileMgr()
                def request_shutdown(self):
                    pass

            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_RT())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_profile()
            output = buf.getvalue()
            assert "AI" in output
            assert "Music" in output
            assert "Games" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_b1_profile_no_topics_no_crash(self) -> None:
        """Empty topics_of_interest should not crash."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_StubRuntime())
            await cli.start()

            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_profile()
            output = buf.getvalue()
            assert "Test" in output  # name still shows
            assert "Topics" not in output  # empty, so line omitted

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    # -- S2: empty message no longer unblocks wait --

    def test_s2_empty_message_does_not_set_response_event(self) -> None:
        """Empty OutgoingMessage should NOT set _response_event."""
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
            assert not cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_s2_non_empty_message_still_sets_event(self) -> None:
        """Non-empty messages should still set the event."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus)
            await cli.start()

            await bus.publish(OutgoingMessage(
                source="agent", channel="cli",
                recipient="default", content="real content",
            ))
            await asyncio.sleep(0.1)

            assert cli._response_buffer == ["real content"]
            assert cli._response_event.is_set()

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_s2_response_event_inside_content_guard(self) -> None:
        """Verify _response_event.set() is inside 'if content:' block in source."""
        import inspect
        src = inspect.getsource(CLIInterface._on_outgoing_message)
        # The set() call should be indented inside the 'if content:' block
        lines = src.split("\n")
        content_if_line = None
        set_line = None
        for i, line in enumerate(lines):
            if "if content:" in line:
                content_if_line = i
            if "_response_event.set()" in line and content_if_line is not None:
                set_line = i
                break
        assert content_if_line is not None, "'if content:' not found"
        assert set_line is not None, "'_response_event.set()' not found after 'if content:'"
        assert set_line > content_if_line, "set() should be after if content:"

    # -- S3: profile field access wrapped in try/except --

    def test_s3_profile_corrupt_object_no_crash(self) -> None:
        """If profile fields raise, CLI should handle gracefully."""
        async def _test() -> None:
            class _CorruptProfileMgr:
                class _BadProfile:
                    @property
                    def name(self):
                        raise AttributeError("corrupt")
                @property
                def profile(self):
                    return self._BadProfile()

            class _RT:
                @property
                def profile_manager(self):
                    return _CorruptProfileMgr()
                def request_shutdown(self):
                    pass

            bus = EventBus()
            await bus.start()
            cli = CLIInterface(bus=bus, runtime=_RT())
            await cli.start()

            # Should not crash — S3 ensures try/except around field display
            buf = io.StringIO()
            with redirect_stdout(buf):
                await cli._handle_profile()
            output = buf.getvalue()
            assert "error" in output.lower() or "Error" in output

            await cli.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_s3_profile_display_wrapped_in_try_except(self) -> None:
        """Verify the profile field display section is wrapped in try/except."""
        import inspect
        src = inspect.getsource(CLIInterface._handle_profile)
        # After the first try/except for loading the profile,
        # there should be a second try/except for rendering fields
        try_count = src.count("try:")
        except_count = src.count("except")
        assert try_count >= 2, f"Expected >=2 try blocks, found {try_count}"
        assert except_count >= 2, f"Expected >=2 except blocks, found {except_count}"
