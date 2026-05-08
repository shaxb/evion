"""Tests for F2 — Event Bus.

Covers all acceptance criteria:
  AC1: EventBus can be created and started
  AC2: publish() delivers events to all matching subscribers
  AC3: Subscribing with event_types filter only receives those types
  AC4: Subscribing with filter_fn correctly applies custom filtering
  AC5: A failing handler doesn't crash the bus or block other handlers
  AC6: unsubscribe() stops a handler from receiving events
  AC7: Event types are properly validated via Pydantic
  AC8: Bus integrates into Runtime lifecycle (start/stop)
  AC9: Metrics are tracked: publish count, handler error count
"""

from __future__ import annotations

import asyncio
import logging as _logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from evion.core.bus import EventBus, BusMetrics
from evion.core.events import (
    Priority,
    Event,
    IncomingMessage,
    OutgoingMessage,
    Command,
    Notification,
    ToolResult,
    ConnectorEvent,
    SystemEvent,
    WatcherAlert,
)
from evion.core.config import Config
from evion.core.runtime import Runtime


# ============================================================================
# Helpers
# ============================================================================


@pytest.fixture
def tmp_dir(tmp_path: Path):
    """Provide a temporary directory and cd into it for isolation."""
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    yield tmp_path
    os.chdir(original_cwd)


@pytest.fixture
def sample_config_yaml(tmp_dir: Path) -> Path:
    """Create a minimal valid config.yaml in tmp_dir."""
    config_data = {
        "core": {"data_dir": str(tmp_dir / "data"), "log_level": "DEBUG", "shutdown_timeout": 5.0},
        "llm": {"api_key": "test-key"},
        "logging": {
            "level": "DEBUG",
            "file": str(tmp_dir / "data" / "evion.log"),
        },
    }
    config_path = tmp_dir / "config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")
    return config_path


def _cleanup_logging():
    """Close all log handlers to release file locks (Windows)."""
    for handler in _logging.getLogger().handlers[:]:
        handler.close()
        _logging.getLogger().removeHandler(handler)


# ============================================================================
# AC1 — EventBus can be created and started
# ============================================================================


class TestAC1_BusCreationStart:
    """AC1: EventBus can be created and started."""

    def test_create_bus(self):
        """EventBus can be instantiated."""
        bus = EventBus()
        assert isinstance(bus, EventBus)
        assert not bus.running

    def test_start_bus(self):
        async def _test():
            bus = EventBus()
            await bus.start()
            assert bus.running
            await bus.stop()

        asyncio.run(_test())

    def test_stop_bus(self):
        async def _test():
            bus = EventBus()
            await bus.start()
            assert bus.running
            await bus.stop()
            assert not bus.running

        asyncio.run(_test())

    def test_double_start_is_safe(self):
        """Starting an already-running bus should be a no-op."""
        async def _test():
            bus = EventBus()
            await bus.start()
            await bus.start()  # Should not raise
            assert bus.running
            await bus.stop()

        asyncio.run(_test())

    def test_double_stop_is_safe(self):
        """Stopping an already-stopped bus should be a no-op."""
        async def _test():
            bus = EventBus()
            await bus.start()
            await bus.stop()
            await bus.stop()  # Should not raise

        asyncio.run(_test())

    def test_custom_history_size(self):
        """History size can be configured."""
        bus = EventBus(history_size=10)
        assert bus.history == []  # Empty at start


# ============================================================================
# AC2 — publish() delivers events to all matching subscribers
# ============================================================================


class TestAC2_PublishDelivery:
    """AC2: publish() delivers events to all matching subscribers."""

    def test_publish_to_single_subscriber(self):
        """A single subscriber receives a published event."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler)
            event = Event(source="test")
            await bus.publish(event)

            # Allow dispatch loop to process
            await asyncio.sleep(0.05)
            assert len(received) == 1
            assert received[0].id == event.id
            await bus.stop()

        asyncio.run(_test())

    def test_publish_to_multiple_subscribers(self):
        """Multiple subscribers all receive the same event."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received_a = []
            received_b = []
            received_c = []

            async def handler_a(event: Event):
                received_a.append(event)

            async def handler_b(event: Event):
                received_b.append(event)

            async def handler_c(event: Event):
                received_c.append(event)

            bus.subscribe(handler_a)
            bus.subscribe(handler_b)
            bus.subscribe(handler_c)

            event = IncomingMessage(
                source="test", channel="cli", sender="user", content="hello"
            )
            await bus.publish(event)
            await asyncio.sleep(0.05)

            assert len(received_a) == 1
            assert len(received_b) == 1
            assert len(received_c) == 1
            await bus.stop()

        asyncio.run(_test())

    def test_publish_multiple_events(self):
        """Multiple events are all delivered in order."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event.event_type)

            bus.subscribe(handler)

            await bus.publish(IncomingMessage(
                source="test", channel="cli", sender="user", content="one"
            ))
            await bus.publish(Command(source="test", raw_input="/help"))
            await bus.publish(Notification(
                source="agent", title="Alert", body="Something happened"
            ))

            await asyncio.sleep(0.1)
            assert len(received) == 3
            assert received[0] == "incoming_message"
            assert received[1] == "command"
            assert received[2] == "notification"
            await bus.stop()

        asyncio.run(_test())

    def test_event_stored_in_history(self):
        """Published events appear in the history buffer."""
        async def _test():
            bus = EventBus()
            await bus.start()

            event = Event(source="test")
            await bus.publish(event)
            assert len(bus.history) == 1
            assert bus.history[0].id == event.id
            await bus.stop()

        asyncio.run(_test())

    def test_history_ring_buffer_limit(self):
        """History should cap at the configured size."""
        async def _test():
            bus = EventBus(history_size=5)
            await bus.start()

            for i in range(10):
                await bus.publish(Event(source=f"test-{i}"))

            assert len(bus.history) == 5
            # The oldest 5 should have been dropped
            sources = [e.source for e in bus.history]
            assert sources == [f"test-{i}" for i in range(5, 10)]
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# AC3 — event_types filter only receives those types
# ============================================================================


class TestAC3_EventTypeFilter:
    """AC3: Subscribing with event_types filter only receives those types."""

    def test_filter_by_single_event_type(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler, event_types=["incoming_message"])

            # Publish various event types
            await bus.publish(IncomingMessage(
                source="test", channel="cli", sender="user", content="hello"
            ))
            await bus.publish(Command(source="test", raw_input="/help"))
            await bus.publish(Notification(
                source="agent", title="Alert", body="body"
            ))

            await asyncio.sleep(0.05)
            assert len(received) == 1
            assert received[0].event_type == "incoming_message"
            await bus.stop()

        asyncio.run(_test())

    def test_filter_by_multiple_event_types(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event.event_type)

            bus.subscribe(handler, event_types=["incoming_message", "command"])

            await bus.publish(IncomingMessage(
                source="test", channel="cli", sender="user", content="hello"
            ))
            await bus.publish(Command(source="test", raw_input="/help"))
            await bus.publish(Notification(
                source="agent", title="Alert", body="body"
            ))
            await bus.publish(ToolResult(
                source="tools", tool_name="search", success=True
            ))

            await asyncio.sleep(0.05)
            assert len(received) == 2
            assert "incoming_message" in received
            assert "command" in received
            await bus.stop()

        asyncio.run(_test())

    def test_no_filter_receives_all(self):
        """Subscriber without event_types filter receives all events."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler)  # No filter

            await bus.publish(IncomingMessage(
                source="test", channel="cli", sender="user", content="hello"
            ))
            await bus.publish(Command(source="test", raw_input="/help"))

            await asyncio.sleep(0.05)
            assert len(received) == 2
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# AC4 — filter_fn custom filtering
# ============================================================================


class TestAC4_FilterFn:
    """AC4: Subscribing with filter_fn correctly applies custom filtering."""

    def test_filter_fn_by_source(self):
        """filter_fn can filter events by source."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler, filter_fn=lambda e: e.source == "telegram")

            await bus.publish(IncomingMessage(
                source="telegram", channel="telegram", sender="user", content="hi"
            ))
            await bus.publish(IncomingMessage(
                source="email", channel="email", sender="user", content="hi"
            ))

            await asyncio.sleep(0.05)
            assert len(received) == 1
            assert received[0].source == "telegram"
            await bus.stop()

        asyncio.run(_test())

    def test_filter_fn_combined_with_event_types(self):
        """Both event_types and filter_fn are applied together (AND logic)."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(
                handler,
                event_types=["incoming_message"],
                filter_fn=lambda e: e.source == "telegram",
            )

            # incoming_message from telegram → match
            await bus.publish(IncomingMessage(
                source="telegram", channel="telegram", sender="user", content="yes"
            ))
            # incoming_message from email → no match (filter_fn rejects)
            await bus.publish(IncomingMessage(
                source="email", channel="email", sender="user", content="no"
            ))
            # command from telegram → no match (event_type rejects)
            await bus.publish(Command(source="telegram", raw_input="/cmd"))

            await asyncio.sleep(0.05)
            assert len(received) == 1
            assert received[0].source == "telegram"
            assert received[0].event_type == "incoming_message"
            await bus.stop()

        asyncio.run(_test())

    def test_filter_fn_by_priority(self):
        """filter_fn can filter by event priority."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler, filter_fn=lambda e: e.priority == Priority.critical)

            await bus.publish(Event(source="test", priority=Priority.critical))
            await bus.publish(Event(source="test", priority=Priority.normal))
            await bus.publish(Event(source="test", priority=Priority.low))

            await asyncio.sleep(0.05)
            assert len(received) == 1
            assert received[0].priority == Priority.critical
            await bus.stop()

        asyncio.run(_test())

    def test_broken_filter_fn_does_not_crash(self):
        """A filter_fn that raises an exception should not crash the bus."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received_good = []

            async def good_handler(event: Event):
                received_good.append(event)

            def bad_filter(event: Event) -> bool:
                raise ValueError("broken filter")

            bus.subscribe(good_handler)  # No filter — gets everything
            bus.subscribe(good_handler, filter_fn=bad_filter)

            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.05)

            # Good handler should still receive the event
            assert len(received_good) >= 1
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# AC5 — Failing handler doesn't crash the bus
# ============================================================================


class TestAC5_FailingHandler:
    """AC5: A failing handler doesn't crash the bus or block other handlers."""

    def test_failing_handler_does_not_crash_bus(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def bad_handler(event: Event):
                raise RuntimeError("I am broken!")

            async def good_handler(event: Event):
                received.append(event)

            bus.subscribe(bad_handler)
            bus.subscribe(good_handler)

            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.1)

            # Good handler should still receive the event
            assert len(received) == 1
            # Bus should still be running
            assert bus.running
            await bus.stop()

        asyncio.run(_test())

    def test_failing_handler_increments_error_metric(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            async def bad_handler(event: Event):
                raise RuntimeError("Boom!")

            bus.subscribe(bad_handler)
            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.1)

            assert bus.metrics.handler_errors >= 1
            await bus.stop()

        asyncio.run(_test())

    def test_slow_handler_does_not_block_fast_handler(self):
        """Each subscriber has its own queue — slow handlers don't block fast ones."""
        async def _test():
            bus = EventBus()
            await bus.start()

            fast_received = []
            slow_received = []

            async def slow_handler(event: Event):
                await asyncio.sleep(0.3)
                slow_received.append(event)

            async def fast_handler(event: Event):
                fast_received.append(event)

            bus.subscribe(slow_handler)
            bus.subscribe(fast_handler)

            await bus.publish(Event(source="test"))
            # Fast handler should get it quickly
            await asyncio.sleep(0.05)
            assert len(fast_received) == 1

            # Slow handler hasn't finished yet
            # (Give slow handler time to finish)
            await asyncio.sleep(0.4)
            assert len(slow_received) == 1
            await bus.stop()

        asyncio.run(_test())

    def test_multiple_failures_dont_stop_dispatch(self):
        """Multiple consecutive failures in a handler don't stop the dispatch loop."""
        async def _test():
            bus = EventBus()
            await bus.start()

            good_received = []

            async def bad_handler(event: Event):
                raise Exception("fail")

            async def good_handler(event: Event):
                good_received.append(event)

            bus.subscribe(bad_handler)
            bus.subscribe(good_handler)

            for _ in range(5):
                await bus.publish(Event(source="test"))

            await asyncio.sleep(0.2)
            assert len(good_received) == 5
            assert bus.metrics.handler_errors == 5
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# AC6 — unsubscribe() stops delivery
# ============================================================================


class TestAC6_Unsubscribe:
    """AC6: unsubscribe() stops a handler from receiving events."""

    def test_unsubscribe_stops_delivery(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            received = []

            async def handler(event: Event):
                received.append(event)

            sub_id = bus.subscribe(handler)
            await bus.publish(Event(source="before"))
            await asyncio.sleep(0.05)
            assert len(received) == 1

            bus.unsubscribe(sub_id)
            await bus.publish(Event(source="after"))
            await asyncio.sleep(0.05)
            # Should still be 1 — no new events delivered
            assert len(received) == 1
            await bus.stop()

        asyncio.run(_test())

    def test_unsubscribe_unknown_id_no_crash(self):
        """Unsubscribing with an unknown ID should not crash."""
        async def _test():
            bus = EventBus()
            await bus.start()
            bus.unsubscribe("nonexistent-id")  # Should just log a warning
            await bus.stop()

        asyncio.run(_test())

    def test_unsubscribe_returns_subscription_id(self):
        """subscribe() should return a valid subscription ID."""
        async def _test():
            bus = EventBus()
            await bus.start()

            async def handler(event: Event):
                pass

            sub_id = bus.subscribe(handler)
            assert isinstance(sub_id, str)
            # Should be a valid UUID
            uuid.UUID(sub_id)
            bus.unsubscribe(sub_id)
            await bus.stop()

        asyncio.run(_test())

    def test_other_subscribers_unaffected_by_unsubscribe(self):
        """Unsubscribing one handler doesn't affect others."""
        async def _test():
            bus = EventBus()
            await bus.start()

            received_a = []
            received_b = []

            async def handler_a(event: Event):
                received_a.append(event)

            async def handler_b(event: Event):
                received_b.append(event)

            sub_a = bus.subscribe(handler_a)
            bus.subscribe(handler_b)

            bus.unsubscribe(sub_a)

            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.05)

            assert len(received_a) == 0  # Unsubscribed
            assert len(received_b) == 1  # Still active
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# AC7 — Event types validated via Pydantic
# ============================================================================


class TestAC7_EventValidation:
    """AC7: Event types are properly validated via Pydantic."""

    def test_base_event_defaults(self):
        event = Event(source="test")
        assert event.event_type == "event"
        assert event.source == "test"
        assert event.priority == Priority.normal
        assert isinstance(event.id, str)
        uuid.UUID(event.id)  # Should be a valid UUID
        assert isinstance(event.timestamp, datetime)
        assert event.payload == {}
        assert event.metadata == {}

    def test_incoming_message_fields(self):
        msg = IncomingMessage(
            source="telegram", channel="telegram", sender="john",
            content="Hello!", thread_id="t-123"
        )
        assert msg.event_type == "incoming_message"
        assert msg.channel == "telegram"
        assert msg.sender == "john"
        assert msg.content == "Hello!"
        assert msg.thread_id == "t-123"

    def test_outgoing_message_fields(self):
        msg = OutgoingMessage(
            source="agent", channel="telegram", recipient="john",
            content="Hi there!"
        )
        assert msg.event_type == "outgoing_message"
        assert msg.channel == "telegram"
        assert msg.recipient == "john"

    def test_command_fields(self):
        cmd = Command(source="cli", raw_input="/search test", parsed_intent="search")
        assert cmd.event_type == "command"
        assert cmd.raw_input == "/search test"
        assert cmd.parsed_intent == "search"

    def test_notification_fields(self):
        notif = Notification(
            source="agent", urgency="high", title="Alert", body="Something happened"
        )
        assert notif.event_type == "notification"
        assert notif.urgency == "high"
        assert notif.title == "Alert"

    def test_tool_result_fields(self):
        result = ToolResult(
            source="tools", tool_name="web_search", success=True,
            result={"data": "found"}, error=None
        )
        assert result.event_type == "tool_result"
        assert result.tool_name == "web_search"
        assert result.success is True
        assert result.result == {"data": "found"}
        assert result.error is None

    def test_tool_result_failure(self):
        result = ToolResult(
            source="tools", tool_name="web_search", success=False,
            error="Connection timeout"
        )
        assert result.success is False
        assert result.error == "Connection timeout"

    def test_connector_event_fields(self):
        evt = ConnectorEvent(
            source="telegram_connector", connector_name="telegram",
            event_data={"update_id": 123}
        )
        assert evt.event_type == "connector_event"
        assert evt.connector_name == "telegram"

    def test_system_event_fields(self):
        evt = SystemEvent(source="runtime", system_type="startup", details="Ready")
        assert evt.event_type == "system_event"
        assert evt.system_type == "startup"

    def test_watcher_alert_fields(self):
        alert = WatcherAlert(
            source="watcher", watcher_id="w-1",
            condition="price > 100", current_value=105.5
        )
        assert alert.event_type == "watcher_alert"
        assert alert.watcher_id == "w-1"
        assert alert.condition == "price > 100"
        assert alert.current_value == 105.5

    def test_priority_enum_values(self):
        assert Priority.critical.value == "critical"
        assert Priority.high.value == "high"
        assert Priority.normal.value == "normal"
        assert Priority.low.value == "low"

    def test_event_with_custom_priority(self):
        event = Event(source="test", priority=Priority.critical)
        assert event.priority == Priority.critical

    def test_incoming_message_missing_required_field(self):
        """Missing required fields should raise ValidationError."""
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            IncomingMessage(source="test")  # Missing channel, sender, content

    def test_event_timestamp_is_utc(self):
        event = Event(source="test")
        assert event.timestamp.tzinfo is not None


# ============================================================================
# AC8 — Bus integrates into Runtime lifecycle
# ============================================================================


class TestAC8_RuntimeIntegration:
    """AC8: Bus integrates into Runtime lifecycle (start/stop)."""

    def test_runtime_creates_bus_on_start(self, sample_config_yaml: Path):
        async def _test():
            runtime = Runtime()
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()
                assert runtime.bus is not None
                assert isinstance(runtime.bus, EventBus)
                assert runtime.bus.running
                await runtime.shutdown()
            _cleanup_logging()

        asyncio.run(_test())

    def test_runtime_stops_bus_on_shutdown(self, sample_config_yaml: Path):
        async def _test():
            runtime = Runtime()
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()
                bus = runtime.bus
                assert bus.running
                await runtime.shutdown()
                assert not bus.running
            _cleanup_logging()

        asyncio.run(_test())

    def test_bus_property_raises_before_start(self):
        """Accessing bus before start() should raise RuntimeError."""
        runtime = Runtime()
        with pytest.raises(RuntimeError, match="not started"):
            _ = runtime.bus

    def test_runtime_publishes_startup_event(self, sample_config_yaml: Path):
        """Runtime should publish a SystemEvent on startup."""
        async def _test():
            runtime = Runtime()
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()

                # Check history for startup event
                history = runtime.bus.history
                startup_events = [
                    e for e in history
                    if isinstance(e, SystemEvent) and e.system_type == "startup"
                ]
                assert len(startup_events) >= 1
                await runtime.shutdown()
            _cleanup_logging()

        asyncio.run(_test())

    def test_runtime_publishes_shutdown_event(self, sample_config_yaml: Path):
        """Runtime should publish a SystemEvent on shutdown."""
        async def _test():
            runtime = Runtime()
            received = []

            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()

                async def capture_shutdown(event: Event):
                    if isinstance(event, SystemEvent) and event.system_type == "shutdown":
                        received.append(event)

                runtime.bus.subscribe(capture_shutdown, event_types=["system_event"])
                await runtime.shutdown()

            # Shutdown event should have been published before bus stopped
            # Check history instead since handler may not get dispatched after stop
            shutdown_events = [
                e for e in runtime.bus.history
                if isinstance(e, SystemEvent) and e.system_type == "shutdown"
            ]
            assert len(shutdown_events) >= 1
            _cleanup_logging()

        asyncio.run(_test())


# ============================================================================
# AC9 — Metrics tracked
# ============================================================================


class TestAC9_Metrics:
    """AC9: Metrics are tracked: publish count, handler error count."""

    def test_initial_metrics_zero(self):
        bus = EventBus()
        assert bus.metrics.events_published == 0
        assert bus.metrics.events_dispatched == 0
        assert bus.metrics.handler_errors == 0

    def test_metrics_type(self):
        bus = EventBus()
        assert isinstance(bus.metrics, BusMetrics)

    def test_publish_count_incremented(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            await bus.publish(Event(source="test"))
            await bus.publish(Event(source="test"))
            await bus.publish(Event(source="test"))

            assert bus.metrics.events_published == 3
            await bus.stop()

        asyncio.run(_test())

    def test_dispatch_count_incremented(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            async def handler(event: Event):
                pass

            bus.subscribe(handler)

            await bus.publish(Event(source="test"))
            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.1)

            assert bus.metrics.events_dispatched == 2
            await bus.stop()

        asyncio.run(_test())

    def test_error_count_incremented(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            async def bad_handler(event: Event):
                raise Exception("fail")

            bus.subscribe(bad_handler)

            await bus.publish(Event(source="test"))
            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.1)

            assert bus.metrics.handler_errors == 2
            await bus.stop()

        asyncio.run(_test())

    def test_dispatch_count_with_multiple_subscribers(self):
        """Each subscriber dispatch counts separately."""
        async def _test():
            bus = EventBus()
            await bus.start()

            async def handler(event: Event):
                pass

            bus.subscribe(handler)
            bus.subscribe(handler)

            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.1)

            # 1 event × 2 subscribers = 2 dispatches
            assert bus.metrics.events_dispatched == 2
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# Additional: wait_for() convenience method
# ============================================================================


class TestWaitFor:
    """Test the wait_for() convenience method."""

    def test_wait_for_receives_event(self):
        async def _test():
            bus = EventBus()
            await bus.start()

            async def _publish_delayed():
                await asyncio.sleep(0.05)
                await bus.publish(IncomingMessage(
                    source="test", channel="cli", sender="user", content="hello"
                ))

            asyncio.create_task(_publish_delayed())
            event = await bus.wait_for("incoming_message", timeout=2.0)
            assert event.event_type == "incoming_message"
            await bus.stop()

        asyncio.run(_test())

    def test_wait_for_timeout(self):
        """wait_for should raise TimeoutError if no matching event arrives."""
        async def _test():
            bus = EventBus()
            await bus.start()

            with pytest.raises(asyncio.TimeoutError):
                await bus.wait_for("incoming_message", timeout=0.1)

            await bus.stop()

        asyncio.run(_test())

    def test_wait_for_with_filter_fn(self):
        """wait_for should respect filter_fn."""
        async def _test():
            bus = EventBus()
            await bus.start()

            async def _publish_delayed():
                await asyncio.sleep(0.05)
                # This one won't match the filter
                await bus.publish(IncomingMessage(
                    source="email", channel="email", sender="user", content="no"
                ))
                await asyncio.sleep(0.05)
                # This one will match
                await bus.publish(IncomingMessage(
                    source="telegram", channel="telegram", sender="user", content="yes"
                ))

            asyncio.create_task(_publish_delayed())
            event = await bus.wait_for(
                "incoming_message",
                timeout=2.0,
                filter_fn=lambda e: e.source == "telegram",
            )
            assert event.source == "telegram"
            await bus.stop()

        asyncio.run(_test())

    def test_wait_for_auto_unsubscribes(self):
        """wait_for should clean up its subscription after completion."""
        async def _test():
            bus = EventBus()
            await bus.start()

            initial_count = len(bus._subscriptions)

            async def _publish_delayed():
                await asyncio.sleep(0.05)
                await bus.publish(Event(source="test"))

            asyncio.create_task(_publish_delayed())
            await bus.wait_for("event", timeout=2.0)

            # Subscription should have been removed
            await asyncio.sleep(0.05)
            assert len(bus._subscriptions) == initial_count
            await bus.stop()

        asyncio.run(_test())


# ============================================================================
# Edge cases
# ============================================================================


class TestEdgeCases:
    """Additional edge case and boundary tests."""

    def test_subscribe_before_start(self):
        """Subscribing before start() is allowed; handler activates on start."""
        async def _test():
            bus = EventBus()
            received = []

            async def handler(event: Event):
                received.append(event)

            bus.subscribe(handler)
            await bus.start()

            await bus.publish(Event(source="test"))
            await asyncio.sleep(0.05)
            assert len(received) == 1
            await bus.stop()

        asyncio.run(_test())

    def test_publish_without_subscribers(self):
        """Publishing with no subscribers should not crash."""
        async def _test():
            bus = EventBus()
            await bus.start()
            await bus.publish(Event(source="test"))
            assert bus.metrics.events_published == 1
            await bus.stop()

        asyncio.run(_test())

    def test_event_all_exports(self):
        """events.py __all__ should list all event types."""
        import evion.core.events as mod
        assert hasattr(mod, "__all__")
        assert "Event" in mod.__all__
        assert "IncomingMessage" in mod.__all__
        assert "OutgoingMessage" in mod.__all__
        assert "Command" in mod.__all__
        assert "Notification" in mod.__all__
        assert "ToolResult" in mod.__all__
        assert "ConnectorEvent" in mod.__all__
        assert "SystemEvent" in mod.__all__
        assert "WatcherAlert" in mod.__all__
        assert "Priority" in mod.__all__

    def test_bus_all_exports(self):
        """bus.py __all__ should list EventBus."""
        import evion.core.bus as mod
        assert hasattr(mod, "__all__")
        assert "EventBus" in mod.__all__

    def test_event_subclass_inherits_base_fields(self):
        """All subclasses should inherit base Event fields."""
        msg = IncomingMessage(
            source="test", channel="cli", sender="user", content="hello",
            priority=Priority.high, metadata={"key": "value"},
        )
        assert msg.priority == Priority.high
        assert msg.metadata == {"key": "value"}
        assert isinstance(msg.id, str)
        assert isinstance(msg.timestamp, datetime)

    def test_event_serialization(self):
        """Events should be serializable to dict (Pydantic model_dump)."""
        event = IncomingMessage(
            source="test", channel="cli", sender="user", content="hello"
        )
        data = event.model_dump()
        assert isinstance(data, dict)
        assert data["event_type"] == "incoming_message"
        assert data["channel"] == "cli"
        assert data["source"] == "test"


# ============================================================================
# Round 5 fixes — Reviewer issues B1, B2, S1, S2, S3
# ============================================================================


class TestRound5_BusMetricsExport:
    """B1: BusMetrics should be in bus.py __all__."""

    def test_bus_metrics_in_all(self):
        import evion.core.bus as mod
        assert "BusMetrics" in mod.__all__

    def test_bus_metrics_importable(self):
        from evion.core.bus import BusMetrics
        assert BusMetrics is not None


class TestRound5_FrozenEvents:
    """B2: Events should be immutable (frozen) after construction."""

    def test_event_is_frozen(self):
        """Base Event should be immutable."""
        from pydantic import ValidationError
        event = Event(source="test")
        with pytest.raises(ValidationError):
            event.source = "hacked"

    def test_event_type_cannot_be_overwritten(self):
        """event_type discriminator cannot be mutated after construction."""
        from pydantic import ValidationError
        msg = IncomingMessage(
            source="test", channel="cli", sender="user", content="hello"
        )
        assert msg.event_type == "incoming_message"
        with pytest.raises(ValidationError):
            msg.event_type = "hacked"

    def test_subclass_event_type_frozen(self):
        """All subclass event_type fields are frozen."""
        from pydantic import ValidationError
        cmd = Command(source="cli", raw_input="/help")
        with pytest.raises(ValidationError):
            cmd.event_type = "not_a_command"

    def test_frozen_event_config(self):
        """Event model_config should have frozen=True."""
        assert Event.model_config.get("frozen") is True


class TestRound5_EventsDroppedMetric:
    """S2: events_dropped counter in BusMetrics."""

    def test_events_dropped_initial_zero(self):
        bus = EventBus()
        assert bus.metrics.events_dropped == 0

    def test_events_dropped_field_exists(self):
        metrics = BusMetrics()
        assert hasattr(metrics, "events_dropped")
        assert metrics.events_dropped == 0

    def test_events_dropped_incremented_on_full_queue(self):
        """When a subscriber queue is full, events_dropped should increment."""
        async def _test():
            bus = EventBus()
            await bus.start()

            block_event = asyncio.Event()

            async def blocking_handler(event: Event):
                await block_event.wait()  # Block forever until released

            bus.subscribe(blocking_handler)

            # First event will be picked up by dispatch loop (blocking in handler)
            # Remaining 1000 fill the queue (maxsize=1000), then one more overflows
            for i in range(1002):
                await bus.publish(Event(source=f"flood-{i}"))

            assert bus.metrics.events_dropped >= 1

            # Release the blocking handler and forcefully clean up
            block_event.set()
            await asyncio.sleep(0.05)
            # Cancel dispatch tasks directly to avoid waiting for all events
            for sub in bus._subscriptions.values():
                if sub.task and not sub.task.done():
                    sub.task.cancel()
            bus._running = False

        asyncio.run(_test())


class TestRound5_PublishAsyncDocstring:
    """S1: publish() should document why it's async."""

    def test_publish_has_async_explanation(self):
        """publish() docstring should explain why it's async."""
        import inspect
        doc = inspect.getdoc(EventBus.publish)
        assert doc is not None
        # Should mention forward-compatibility or similar reasoning
        assert "async" in doc.lower() or "forward" in doc.lower() or "compat" in doc.lower()
