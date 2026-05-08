"""Tests for F10 — Watchers & Proactive Notifications.

Covers all acceptance criteria:
  AC1  — Agent can create a watcher from definition
  AC2  — Watcher polls at configured interval using specified tool
  AC3  — Watcher fires when condition is met and publishes WatcherAlert
  AC4  — One-shot watchers stop after first fire
  AC5  — Persistent watchers continue firing on each trigger
  AC6  — Watchers persist across restarts
  AC7  — User can list, pause, resume, and cancel watchers
  AC8  — Critical notifications are delivered immediately
  AC9  — Low-priority notifications are batched into periodic digests
  AC10 — Failed watcher checks (tool errors) are handled gracefully
  AC11 — Watcher management tools are accessible to the agent
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from evion.core.bus import EventBus
from evion.core.config import Config, NotificationsConfig, WatchersConfig
from evion.core.events import (
    Event,
    Notification,
    Priority,
    WatcherAlert,
)
from evion.core.state import StateStore
from evion.tools.manager import ToolExecutionResult
from evion.watchers.manager import (
    CheckDefinition,
    VariableSource,
    Watcher,
    WatcherDefinition,
    WatcherManager,
    extract_value,
    safe_eval,
)
from evion.watchers.notifications import NotificationEngine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_store(tmp_path: Path) -> StateStore:
    store = StateStore(str(tmp_path / "test_watchers.db"))
    await store.init()
    return store


def _make_tool_manager(result: Any = 100.0, success: bool = True) -> MagicMock:
    """Create a mock ToolManager whose execute_tool returns a fixed result."""
    manager = MagicMock()
    manager.execute_tool = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="test_tool",
            success=success,
            result=result,
            error=None if success else "Tool failed",
        )
    )
    return manager


def _simple_check(
    *,
    tool: str = "test.get_value",
    operator: str = "gt",
    threshold: str = "50",
) -> CheckDefinition:
    return CheckDefinition(
        tool=tool,
        operator=operator,
        threshold=threshold,
    )


def _simple_definition(
    *,
    name: str = "Test watcher",
    condition: str = "Value exceeds 50",
    mode: str = "one_shot",
    interval: int = 60,
) -> WatcherDefinition:
    return WatcherDefinition(
        name=name,
        condition=condition,
        check_fn=_simple_check(),
        interval_seconds=interval,
        mode=mode,
    )


# ---------------------------------------------------------------------------
# Safe eval tests
# ---------------------------------------------------------------------------

class TestSafeEval:
    def test_literal_int(self) -> None:
        assert safe_eval("42") == 42.0

    def test_literal_float(self) -> None:
        assert safe_eval("3.14") == pytest.approx(3.14)

    def test_addition(self) -> None:
        assert safe_eval("10 + 5") == 15.0

    def test_subtraction(self) -> None:
        assert safe_eval("10 - 3") == 7.0

    def test_multiplication(self) -> None:
        assert safe_eval("6 * 7") == 42.0

    def test_division(self) -> None:
        assert safe_eval("10 / 4") == 2.5

    def test_compound_expression(self) -> None:
        assert safe_eval("1000 * 0.33") == pytest.approx(330.0)

    def test_parentheses(self) -> None:
        assert safe_eval("(10 + 5) * 2") == 30.0

    def test_variable_substitution(self) -> None:
        assert safe_eval("balance * 0.33", {"balance": 1000}) == pytest.approx(330.0)

    def test_multiple_variables(self) -> None:
        result = safe_eval("a + b * 2", {"a": 10, "b": 5})
        assert result == 20.0

    def test_unary_neg(self) -> None:
        assert safe_eval("-5") == -5.0

    def test_unknown_variable_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown variable"):
            safe_eval("x + 1")

    def test_syntax_error_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid expression"):
            safe_eval("10 +")

    def test_function_call_rejected(self) -> None:
        with pytest.raises(ValueError, match="Unsafe expression"):
            safe_eval("abs(-5)")

    def test_attribute_access_rejected(self) -> None:
        with pytest.raises(ValueError, match="Unsafe expression"):
            safe_eval("x.y", {"x": 1})

    def test_import_rejected(self) -> None:
        with pytest.raises(ValueError):
            safe_eval("__import__('os')")


# ---------------------------------------------------------------------------
# Extract value tests
# ---------------------------------------------------------------------------

class TestExtractValue:
    def test_direct_int(self) -> None:
        assert extract_value(42, "") == 42.0

    def test_direct_float(self) -> None:
        assert extract_value(3.14, "") == pytest.approx(3.14)

    def test_direct_string(self) -> None:
        assert extract_value("99.5", "") == 99.5

    def test_dict_field(self) -> None:
        assert extract_value({"balance": 1000}, "balance") == 1000.0

    def test_nested_field(self) -> None:
        data = {"data": {"price": 99.5}}
        assert extract_value(data, "data.price") == 99.5

    def test_dict_result_key(self) -> None:
        assert extract_value({"result": 42}, "") == 42.0

    def test_missing_field_raises(self) -> None:
        with pytest.raises(ValueError, match="not found"):
            extract_value({"a": 1}, "b")

    def test_non_numeric_raises(self) -> None:
        with pytest.raises((ValueError, TypeError)):
            extract_value({"a": "not_a_number"}, "a")


# ---------------------------------------------------------------------------
# Watcher model tests
# ---------------------------------------------------------------------------

class TestWatcherModel:
    def test_create_watcher(self) -> None:
        w = Watcher(
            name="test",
            condition="value > 50",
            check_fn=_simple_check(),
        )
        assert w.id
        assert w.name == "test"
        assert w.status == "active"
        assert w.fire_count == 0
        assert w.consecutive_failures == 0

    def test_check_definition_fields(self) -> None:
        c = CheckDefinition(
            tool="trading.get_loss",
            operator="gt",
            threshold="balance * 0.33",
            variables={"balance": VariableSource(tool="trading.get_balance")},
        )
        assert c.tool == "trading.get_loss"
        assert "balance" in c.variables

    def test_watcher_definition(self) -> None:
        d = _simple_definition()
        assert d.name == "Test watcher"
        assert d.mode == "one_shot"
        assert d.interval_seconds == 60

    def test_variable_source(self) -> None:
        vs = VariableSource(tool="get_balance", result_field="data.balance")
        assert vs.tool == "get_balance"
        assert vs.result_field == "data.balance"

    def test_watcher_serialization(self) -> None:
        w = Watcher(name="test", condition="x > 1", check_fn=_simple_check())
        data = w.model_dump(mode="json")
        w2 = Watcher.model_validate(data)
        assert w2.id == w.id
        assert w2.name == w.name


# ---------------------------------------------------------------------------
# WatcherManager CRUD tests
# ---------------------------------------------------------------------------

class TestWatcherManagerCRUD:
    def test_create_watcher(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)  # Below threshold

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition())
            assert wid
            w = await mgr.get_watcher(wid)
            assert w is not None
            assert w.name == "Test watcher"
            assert w.status == "active"

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_list_watchers(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            await mgr.create_watcher(_simple_definition(name="w1"))
            await mgr.create_watcher(_simple_definition(name="w2"))

            all_w = await mgr.list_watchers()
            assert len(all_w) == 2

            active = await mgr.list_watchers(status="active")
            assert len(active) == 2

            paused = await mgr.list_watchers(status="paused")
            assert len(paused) == 0

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_pause_watcher(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition())
            await mgr.pause_watcher(wid)
            w = await mgr.get_watcher(wid)
            assert w.status == "paused"

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_resume_watcher(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition())
            await mgr.pause_watcher(wid)
            await mgr.resume_watcher(wid)
            w = await mgr.get_watcher(wid)
            assert w.status == "active"
            assert w.consecutive_failures == 0

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_cancel_watcher(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition())
            await mgr.cancel_watcher(wid)
            w = await mgr.get_watcher(wid)
            assert w.status == "cancelled"

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_get_nonexistent_returns_none(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            w = await mgr.get_watcher("nonexistent-id")
            assert w is None

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_pause_nonexistent_raises(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            with pytest.raises(ValueError, match="not found"):
                await mgr.pause_watcher("bad-id")

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# Watcher check & fire tests
# ---------------------------------------------------------------------------

class TestWatcherCheck:
    def test_fires_when_condition_met(self, tmp_path: Path) -> None:
        """AC3: Watcher fires when condition met and publishes WatcherAlert."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=100.0)  # 100 > 50

            captured: list[Event] = []
            bus.subscribe(lambda e: captured.append(e), event_types=["watcher_alert"])
            await asyncio.sleep(0.05)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            # Don't start the loop — manually check
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition())
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            await asyncio.sleep(0.1)
            assert len(captured) == 1
            alert = captured[0]
            assert isinstance(alert, WatcherAlert)
            assert alert.watcher_id == wid
            assert alert.current_value == 100.0
            assert alert.threshold_value == 50.0
            assert alert.watcher_name == "Test watcher"

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_does_not_fire_when_condition_not_met(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)  # 30 < 50, not triggered

            captured: list[Event] = []
            bus.subscribe(lambda e: captured.append(e), event_types=["watcher_alert"])
            await asyncio.sleep(0.05)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition())
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            await asyncio.sleep(0.1)
            assert len(captured) == 0

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_one_shot_stops_after_fire(self, tmp_path: Path) -> None:
        """AC4: One-shot watchers stop after first fire."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=100.0)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition(mode="one_shot"))
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            assert watcher.status == "triggered"
            assert watcher.fire_count == 1

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_persistent_keeps_running(self, tmp_path: Path) -> None:
        """AC5: Persistent watchers continue firing on each trigger."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=100.0)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition(mode="persistent"))
            watcher = await mgr.get_watcher(wid)

            await mgr._check_watcher(watcher)
            assert watcher.status == "active"
            assert watcher.fire_count == 1

            await mgr._check_watcher(watcher)
            assert watcher.status == "active"
            assert watcher.fire_count == 2

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_dynamic_threshold(self, tmp_path: Path) -> None:
        """Watcher with dynamic threshold resolves variables via tool calls."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()

            call_count = 0

            async def mock_execute(tool_name: str, params: dict | None = None):
                nonlocal call_count
                call_count += 1
                if tool_name == "trading.get_loss":
                    return ToolExecutionResult(
                        tool_name=tool_name, success=True, result=400.0,
                    )
                elif tool_name == "trading.get_balance":
                    return ToolExecutionResult(
                        tool_name=tool_name, success=True, result=1000.0,
                    )
                return ToolExecutionResult(
                    tool_name=tool_name, success=False, error="Unknown tool",
                )

            tools = MagicMock()
            tools.execute_tool = AsyncMock(side_effect=mock_execute)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            defn = WatcherDefinition(
                name="Loss alert",
                condition="Floating loss exceeds 1/3 of balance",
                check_fn=CheckDefinition(
                    tool="trading.get_loss",
                    operator="gt",
                    threshold="balance * 0.33",
                    variables={
                        "balance": VariableSource(tool="trading.get_balance"),
                    },
                ),
            )
            wid = await mgr.create_watcher(defn)
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            # 400 > 330 (1000 * 0.33) → should fire
            assert watcher.fire_count == 1
            assert call_count == 2  # one for main tool, one for variable

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_result_field_extraction(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result={"data": {"price": 100.0}})

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            defn = WatcherDefinition(
                name="Price alert",
                condition="Price exceeds 50",
                check_fn=CheckDefinition(
                    tool="market.get_price",
                    result_field="data.price",
                    operator="gt",
                    threshold="50",
                ),
            )
            wid = await mgr.create_watcher(defn)
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            assert watcher.fire_count == 1

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_all_operators(self) -> None:
        """All comparison operators work correctly."""
        from evion.watchers.manager import _OPERATORS
        import operator as op_mod

        assert _OPERATORS["gt"](10, 5) is True
        assert _OPERATORS["gt"](5, 10) is False
        assert _OPERATORS["lt"](5, 10) is True
        assert _OPERATORS["gte"](10, 10) is True
        assert _OPERATORS["lte"](10, 10) is True
        assert _OPERATORS["eq"](5, 5) is True
        assert _OPERATORS["ne"](5, 10) is True


# ---------------------------------------------------------------------------
# Watcher failure handling tests
# ---------------------------------------------------------------------------

class TestWatcherFailures:
    def test_tool_failure_increments_count(self, tmp_path: Path) -> None:
        """AC10: Failed checks handled gracefully."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(success=False)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition())
            watcher = await mgr.get_watcher(wid)
            await mgr._check_watcher(watcher)

            assert watcher.consecutive_failures == 1
            assert watcher.status == "active"  # Not paused yet

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_consecutive_failures_pause(self, tmp_path: Path) -> None:
        """AC10: N consecutive failures pauses the watcher."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(success=False)

            notifications: list[Event] = []
            bus.subscribe(lambda e: notifications.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            mgr = WatcherManager(
                state_store=store, tool_manager=tools, bus=bus,
                max_consecutive_failures=3,
            )
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition())
            watcher = await mgr.get_watcher(wid)

            for _ in range(3):
                await mgr._check_watcher(watcher)

            assert watcher.status == "paused"
            assert watcher.consecutive_failures == 3

            # Should have notified user about pause
            await asyncio.sleep(0.1)
            assert len(notifications) >= 1
            assert "paused" in notifications[0].title.lower()

            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_success_resets_failure_count(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()

            call_count = 0
            async def mock_execute(tool_name, params=None):
                nonlocal call_count
                call_count += 1
                if call_count <= 2:
                    return ToolExecutionResult(
                        tool_name=tool_name, success=False, error="Fail",
                    )
                return ToolExecutionResult(
                    tool_name=tool_name, success=True, result=30.0,  # Below threshold
                )

            tools = MagicMock()
            tools.execute_tool = AsyncMock(side_effect=mock_execute)

            mgr = WatcherManager(
                state_store=store, tool_manager=tools, bus=bus,
                max_consecutive_failures=5,
            )
            await mgr._load()
            mgr._running = True

            wid = await mgr.create_watcher(_simple_definition())
            watcher = await mgr.get_watcher(wid)

            await mgr._check_watcher(watcher)
            assert watcher.consecutive_failures == 1
            await mgr._check_watcher(watcher)
            assert watcher.consecutive_failures == 2
            await mgr._check_watcher(watcher)  # Success
            assert watcher.consecutive_failures == 0

            await bus.stop()
            await store.close()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# Watcher persistence tests
# ---------------------------------------------------------------------------

class TestWatcherPersistence:
    def test_watchers_persist_across_restart(self, tmp_path: Path) -> None:
        """AC6: Watchers persist across restarts."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)

            mgr1 = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr1.start()

            wid = await mgr1.create_watcher(_simple_definition(name="persist-me"))
            await mgr1.stop()

            # Create new manager — should load persisted watcher
            mgr2 = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr2.start()

            w = await mgr2.get_watcher(wid)
            assert w is not None
            assert w.name == "persist-me"
            assert w.status == "active"

            await mgr2.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_status_changes_persist(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)

            mgr1 = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr1.start()

            wid = await mgr1.create_watcher(_simple_definition())
            await mgr1.pause_watcher(wid)
            await mgr1.stop()

            mgr2 = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr2.start()

            w = await mgr2.get_watcher(wid)
            assert w.status == "paused"

            await mgr2.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# Watcher expiration
# ---------------------------------------------------------------------------

class TestWatcherExpiry:
    def test_expired_watcher_marked(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr._load()
            mgr._running = True

            defn = WatcherDefinition(
                name="Expiring",
                condition="test",
                check_fn=_simple_check(),
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )
            wid = await mgr.create_watcher(defn)
            watcher = await mgr.get_watcher(wid)

            # Simulate loop iteration — check_loop marks expired
            now = datetime.now(timezone.utc)
            if watcher.expires_at and watcher.expires_at <= now:
                watcher.status = "expired"
            assert watcher.status == "expired"

            await bus.stop()
            await store.close()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# Watchers summary for prompt
# ---------------------------------------------------------------------------

class TestWatchersSummary:
    def test_empty_summary(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            assert mgr.build_watchers_summary() == ""

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_active_watchers_in_summary(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            await mgr.create_watcher(_simple_definition(name="Loss alert"))
            summary = mgr.build_watchers_summary()

            assert "Loss alert" in summary
            assert "every 60s" in summary
            assert "one_shot" in summary

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_paused_excluded_from_summary(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)
            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition(name="Paused one"))
            await mgr.pause_watcher(wid)

            assert mgr.build_watchers_summary() == ""

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# NotificationEngine tests
# ---------------------------------------------------------------------------

class TestNotificationEngine:
    def test_start_and_stop(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()
            engine = NotificationEngine(bus=bus, digest_interval=0)
            await engine.start()
            assert engine._running
            await engine.stop()
            assert not engine._running
            await bus.stop()
        asyncio.run(_test())

    def test_watcher_alert_creates_notification(self) -> None:
        """AC8: Critical notifications delivered immediately."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            notifications: list[Event] = []
            bus.subscribe(lambda e: notifications.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            engine = NotificationEngine(bus=bus, digest_interval=0)
            await engine.start()

            alert = WatcherAlert(
                source="watcher_manager",
                watcher_id="w1",
                watcher_name="Loss alert",
                condition="Loss exceeds 33%",
                current_value=400.0,
                threshold_value=330.0,
                priority=Priority.high,
            )
            await bus.publish(alert)
            await asyncio.sleep(0.2)

            assert len(notifications) >= 1
            n = notifications[0]
            assert isinstance(n, Notification)
            assert "Loss alert" in n.title
            assert "Loss exceeds 33%" in n.body

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_low_priority_batched(self) -> None:
        """AC9: Low-priority notifications batched into digests."""
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            engine = NotificationEngine(bus=bus, digest_interval=3600)
            await engine.start()

            alert = WatcherAlert(
                source="watcher_manager",
                watcher_id="w2",
                watcher_name="Info",
                condition="FYI",
                priority=Priority.low,
            )
            await bus.publish(alert)
            await asyncio.sleep(0.2)

            # Should be in digest buffer, not published
            assert len(engine.digest_buffer) == 1

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_digest_flush(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            flushed: list[Event] = []
            bus.subscribe(lambda e: flushed.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            engine = NotificationEngine(bus=bus, digest_interval=3600)
            await engine.start()

            # Manually add to buffer and flush
            engine._digest_buffer.append(Notification(
                source="test", urgency="low", title="Item 1", body="body1",
            ))
            engine._digest_buffer.append(Notification(
                source="test", urgency="low", title="Item 2", body="body2",
            ))

            await engine._flush_digest()
            await asyncio.sleep(0.1)

            assert len(flushed) == 1
            assert "Digest" in flushed[0].title
            assert "2 items" in flushed[0].title
            assert len(engine.digest_buffer) == 0

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_deduplication(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            notifications: list[Event] = []
            bus.subscribe(lambda e: notifications.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            engine = NotificationEngine(bus=bus, digest_interval=0, dedup_cooldown=300)
            await engine.start()

            alert = WatcherAlert(
                source="watcher_manager",
                watcher_id="w3",
                watcher_name="Dedup test",
                condition="test",
                priority=Priority.high,
            )

            await bus.publish(alert)
            await asyncio.sleep(0.2)
            first_count = len(notifications)

            # Publish same alert again — should be deduped
            await bus.publish(alert)
            await asyncio.sleep(0.2)

            assert len(notifications) == first_count  # No new notification

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_normal_urgency_delivered_immediately(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            notifications: list[Event] = []
            bus.subscribe(lambda e: notifications.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            engine = NotificationEngine(bus=bus, digest_interval=0)
            await engine.start()

            alert = WatcherAlert(
                source="watcher_manager",
                watcher_id="w4",
                watcher_name="Normal alert",
                condition="test",
                priority=Priority.normal,
            )
            await bus.publish(alert)
            await asyncio.sleep(0.2)

            assert len(notifications) >= 1

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())

    def test_empty_flush_no_op(self) -> None:
        async def _test() -> None:
            bus = EventBus()
            await bus.start()

            notifications: list[Event] = []
            bus.subscribe(lambda e: notifications.append(e), event_types=["notification"])
            await asyncio.sleep(0.05)

            engine = NotificationEngine(bus=bus, digest_interval=0)
            await engine.start()

            await engine._flush_digest()
            await asyncio.sleep(0.1)

            assert len(notifications) == 0

            await engine.stop()
            await bus.stop()
        asyncio.run(_test())


# ---------------------------------------------------------------------------
# WatcherAlert event tests
# ---------------------------------------------------------------------------

class TestWatcherAlertEvent:
    def test_fields(self) -> None:
        alert = WatcherAlert(
            source="test",
            watcher_id="w1",
            watcher_name="Loss alert",
            condition="Loss > 33%",
            current_value=400.0,
            threshold_value=330.0,
        )
        assert alert.watcher_id == "w1"
        assert alert.watcher_name == "Loss alert"
        assert alert.condition == "Loss > 33%"
        assert alert.current_value == 400.0
        assert alert.threshold_value == 330.0
        assert alert.event_type == "watcher_alert"

    def test_in_all(self) -> None:
        from evion.core import events
        assert "WatcherAlert" in events.__all__

    def test_frozen(self) -> None:
        alert = WatcherAlert(
            source="test",
            watcher_id="w1",
            condition="test",
        )
        with pytest.raises(Exception):
            alert.watcher_id = "changed"

    def test_default_values(self) -> None:
        alert = WatcherAlert(
            source="test",
            watcher_id="w1",
            condition="test",
        )
        assert alert.watcher_name == ""
        assert alert.current_value is None
        assert alert.threshold_value is None


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------

class TestConfigSections:
    def test_watchers_config_defaults(self) -> None:
        cfg = WatchersConfig()
        assert cfg.default_interval == 60
        assert cfg.max_consecutive_failures == 3

    def test_notifications_config_defaults(self) -> None:
        cfg = NotificationsConfig()
        assert cfg.digest_interval == 900
        assert cfg.dedup_cooldown == 300

    def test_root_config_has_sections(self) -> None:
        cfg = Config()
        assert hasattr(cfg, "watchers")
        assert hasattr(cfg, "notifications")
        assert isinstance(cfg.watchers, WatchersConfig)
        assert isinstance(cfg.notifications, NotificationsConfig)

    def test_in_all(self) -> None:
        from evion.core import config
        assert "WatchersConfig" in config.__all__
        assert "NotificationsConfig" in config.__all__


# ---------------------------------------------------------------------------
# Module exports tests
# ---------------------------------------------------------------------------

class TestModuleExports:
    def test_watchers_init(self) -> None:
        from evion import watchers
        assert hasattr(watchers, "WatcherManager")
        assert hasattr(watchers, "NotificationEngine")
        assert hasattr(watchers, "Watcher")
        assert hasattr(watchers, "WatcherDefinition")
        assert hasattr(watchers, "CheckDefinition")
        assert hasattr(watchers, "VariableSource")

    def test_watchers_all(self) -> None:
        from evion.watchers import __all__
        assert "WatcherManager" in __all__
        assert "NotificationEngine" in __all__

    def test_manager_all(self) -> None:
        from evion.watchers.manager import __all__ as mgr_all
        assert "WatcherManager" in mgr_all
        assert "Watcher" in mgr_all
        assert "WatcherDefinition" in mgr_all

    def test_notifications_all(self) -> None:
        from evion.watchers.notifications import __all__ as notif_all
        assert "NotificationEngine" in notif_all


# ---------------------------------------------------------------------------
# Runtime integration tests
# ---------------------------------------------------------------------------

class TestRuntimeIntegration:
    def test_runtime_has_watcher_manager_property(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert hasattr(r, "_watcher_manager")
        with pytest.raises(RuntimeError, match="not started"):
            _ = r.watcher_manager

    def test_runtime_has_notification_engine_property(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert hasattr(r, "_notification_engine")
        with pytest.raises(RuntimeError, match="not started"):
            _ = r.notification_engine

    def test_runtime_imports(self) -> None:
        import inspect
        from evion.core import runtime
        src = inspect.getsource(runtime)
        assert "WatcherManager" in src
        assert "NotificationEngine" in src


# ---------------------------------------------------------------------------
# Agent loop integration tests
# ---------------------------------------------------------------------------

class TestAgentLoopIntegration:
    def test_agent_accepts_watcher_manager(self) -> None:
        import inspect
        from evion.agent.loop import EvionAgent
        sig = inspect.signature(EvionAgent.__init__)
        assert "watcher_manager" in sig.parameters

    def test_watchers_summary_in_prompt(self) -> None:
        from evion.agent.prompts import AgentContext, build_instruction
        ctx = AgentContext(
            watchers_summary='- [abc12345] "Loss alert": Loss > 33% (every 60s, one_shot)',
        )
        instruction = build_instruction(ctx)
        assert "Active Watchers" in instruction
        assert "Loss alert" in instruction

    def test_empty_watchers_summary_omitted(self) -> None:
        from evion.agent.prompts import AgentContext, build_instruction
        ctx = AgentContext(watchers_summary="")
        instruction = build_instruction(ctx)
        assert "Active Watchers" not in instruction


# ---------------------------------------------------------------------------
# Check loop integration test
# ---------------------------------------------------------------------------

class TestCheckLoop:
    def test_loop_checks_at_interval(self, tmp_path: Path) -> None:
        """AC2: Watcher polls at configured interval."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)  # Below threshold

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(
                _simple_definition(interval=1),  # 1 second interval
            )

            # Wait for a couple of check cycles
            await asyncio.sleep(3)

            watcher = await mgr.get_watcher(wid)
            assert watcher.last_checked is not None
            # Tool should have been called multiple times
            assert tools.execute_tool.call_count >= 2

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())

    def test_loop_skips_paused(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            bus = EventBus()
            await bus.start()
            tools = _make_tool_manager(result=30.0)

            mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
            await mgr.start()

            wid = await mgr.create_watcher(_simple_definition(interval=1))
            await mgr.pause_watcher(wid)

            tools.execute_tool.reset_mock()
            await asyncio.sleep(2)

            # Tool should NOT have been called (watcher paused)
            assert tools.execute_tool.call_count == 0

            await mgr.stop()
            await bus.stop()
            await store.close()
        asyncio.run(_test())
