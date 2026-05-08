"""Tests for F5 — Agent Loop (Google ADK + ReAct).

Covers all 13 acceptance criteria:
  AC1  — ADK Agent is created with Gemini model from config
  AC2  — Agent receives a user command (via event bus) and produces a response
  AC3  — Agent calls tools via bridged ToolManager when needed
  AC4  — Multi-step reasoning works (agent chains multiple tool calls)
  AC5  — Agent retries with different approach when a tool fails
  AC6  — Self-reflection evaluates whether the task was actually solved
  AC7  — Conversation context is maintained across turns
  AC8  — System prompt (instruction) includes available tools and dynamic context
  AC9  — Full reasoning trace is logged to state store
  AC10 — Agent publishes response via event bus (not directly to CLI)
  AC11 — Agent handles events from bus, not just user commands
  AC12 — before_tool_call callback fires before every tool execution
  AC13 — after_tool_call callback logs every tool result
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest

# -- Modules under test (non-ADK) --
from evion.agent.prompts import AgentContext, build_instruction
from evion.agent.reflection import (
    ReflectionResult,
    format_reflection_context,
    run_reflection,
    _parse_reflection_json,
    _reflect_heuristic,
)
from evion.agent.tool_bridge import (
    bridge_tools,
    bridge_single_tool,
    _sanitize_name,
    _format_result,
)
from evion.core.events import (
    Command,
    ConnectorEvent,
    Event,
    Notification,
    OutgoingMessage,
    Priority,
    ToolResult,
    WatcherAlert,
)
from evion.tools.mcp_client import ToolDefinition
from evion.tools.manager import ToolExecutionResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_state(tmp_path: Path) -> Any:
    """Create and initialize a real StateStore for integration tests."""
    from evion.core.state import StateStore
    store = StateStore(str(tmp_path / "test.db"))
    await store.init()
    return store


def _make_mock_tool_manager(*, terminal_enabled: bool = True) -> MagicMock:
    """Create a mock ToolManager with async methods."""
    manager = MagicMock()

    terminal_def = ToolDefinition(
        name="terminal",
        description="Execute shell commands",
        input_schema={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command"},
                "timeout": {"type": "integer", "description": "Timeout seconds"},
            },
            "required": ["command"],
        },
        server_id="__builtin__",
    )

    if terminal_enabled:
        manager.get_available_tools = AsyncMock(return_value=[terminal_def])
    else:
        manager.get_available_tools = AsyncMock(return_value=[])

    manager.execute_tool = AsyncMock(
        return_value=ToolExecutionResult(
            tool_name="terminal",
            success=True,
            result={"stdout": "hello world", "stderr": "", "exit_code": 0},
            duration_ms=50,
        )
    )
    return manager


def _make_mock_bus() -> MagicMock:
    """Create a mock EventBus."""
    bus = MagicMock()
    bus.subscribe = MagicMock(return_value="sub-1")
    bus.unsubscribe = MagicMock()
    bus.publish = AsyncMock()
    return bus


# ===================================================================
# AC1 — ADK Agent is created with Gemini model from config
# ===================================================================

class TestAC1_ADKAgentCreation:
    """ADK Agent is created with Gemini model from config."""

    def test_evion_agent_stores_model(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, model="gemini-2.5-flash")
        assert agent._model == "gemini-2.5-flash"

    def test_evion_agent_stores_temperature(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, temperature=0.5)
        assert agent._temperature == 0.5

    def test_evion_agent_stores_max_tokens(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, max_tokens=4096)
        assert agent._max_tokens == 4096

    def test_evion_agent_stores_personality(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, personality="Be concise.")
        assert agent._personality == "Be concise."

    def test_evion_agent_stores_max_retries(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, max_reflection_retries=5)
        assert agent._max_retries == 5

    def test_evion_agent_default_values(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager)
        assert agent._model == "gemini-2.5-pro"
        assert agent._temperature == 0.7
        assert agent._max_tokens == 8192
        assert agent._max_retries == 3

    def test_evion_agent_not_running_initially(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager)
        assert agent.running is False
        assert agent.adk_agent is None
        assert agent.runner is None

    def test_agent_config_model(self) -> None:
        from evion.core.config import AgentConfig

        cfg = AgentConfig()
        assert cfg.model == "gemini-2.5-pro"
        assert cfg.temperature == 0.7
        assert cfg.max_tokens == 8192
        assert cfg.max_reflection_retries == 3
        assert cfg.personality != ""

    def test_agent_config_custom_values(self) -> None:
        from evion.core.config import AgentConfig

        cfg = AgentConfig(
            model="gemini-2.5-flash",
            temperature=0.3,
            max_tokens=2048,
            max_reflection_retries=1,
            personality="Be terse.",
        )
        assert cfg.model == "gemini-2.5-flash"
        assert cfg.personality == "Be terse."


# ===================================================================
# AC2 — Agent receives a user command (via event bus) and produces response
# ===================================================================

class TestAC2_EventBusIntegration:
    """Agent receives events via bus and produces responses."""

    def test_start_subscribes_to_bus(self) -> None:
        """Agent subscribes to command, connector_event, watcher_alert, notification."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            with patch("evion.agent.loop.Agent"), \
                 patch("evion.agent.loop.Runner"):
                await agent.start()
                assert agent.running is True
                bus.subscribe.assert_called_once()
                call_args = bus.subscribe.call_args
                # Should subscribe to relevant event types
                event_types = call_args.kwargs.get("event_types") or call_args[1].get("event_types", [])
                assert "command" in event_types
                assert "connector_event" in event_types
                assert "watcher_alert" in event_types
                assert "notification" in event_types
                await agent.stop()

        asyncio.run(_test())

    def test_stop_unsubscribes_from_bus(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            with patch("evion.agent.loop.Agent"), \
                 patch("evion.agent.loop.Runner"):
                await agent.start()
                await agent.stop()
                assert agent.running is False
                bus.unsubscribe.assert_called()

        asyncio.run(_test())

    def test_submit_adds_task_to_queue(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)
            await agent.submit("Hello world")
            assert agent._task_queue.qsize() == 1

        asyncio.run(_test())

    def test_submit_with_priority(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)
            await agent.submit("Urgent!", priority=Priority.critical)
            task = await agent._task_queue.get()
            assert task.priority_num == 0  # critical

        asyncio.run(_test())


# ===================================================================
# AC3 — Agent calls tools via bridged ToolManager
# ===================================================================

class TestAC3_ToolBridging:
    """Agent calls tools via bridged ToolManager when needed."""

    def test_bridge_single_tool_creates_function(self) -> None:
        manager = _make_mock_tool_manager()
        tool_def = ToolDefinition(
            name="read_file",
            description="Read a file from disk",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        )
        fn = bridge_single_tool(tool_def, manager)
        assert callable(fn)
        assert fn.__name__ == "read_file"
        assert "Read a file" in fn.__doc__
        assert fn.__annotations__["path"] is str
        assert fn.__annotations__["return"] is str

    def test_bridge_single_tool_executes(self) -> None:
        async def _test() -> None:
            manager = _make_mock_tool_manager()
            tool_def = ToolDefinition(
                name="terminal",
                description="Run commands",
                input_schema={
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                },
            )
            fn = bridge_single_tool(tool_def, manager)
            result = await fn(command="echo test")
            assert isinstance(result, str)
            manager.execute_tool.assert_called_once_with("terminal", {"command": "echo test"})

        asyncio.run(_test())

    def test_bridge_tools_list(self) -> None:
        manager = _make_mock_tool_manager()
        tool_defs = [
            ToolDefinition(name="tool_a", description="A", input_schema={"type": "object", "properties": {}}),
            ToolDefinition(name="tool_b", description="B", input_schema={"type": "object", "properties": {}}),
        ]
        fns = bridge_tools(tool_defs, manager)
        assert len(fns) == 2
        assert fns[0].__name__ == "tool_a"
        assert fns[1].__name__ == "tool_b"

    def test_bridge_tools_deduplicates_names(self) -> None:
        manager = _make_mock_tool_manager()
        tool_defs = [
            ToolDefinition(name="same_name", description="first"),
            ToolDefinition(name="same_name", description="second"),
        ]
        fns = bridge_tools(tool_defs, manager)
        assert len(fns) == 1  # duplicate skipped

    def test_sanitize_name_valid(self) -> None:
        assert _sanitize_name("read_file") == "read_file"
        assert _sanitize_name("myTool") == "myTool"

    def test_sanitize_name_replaces_special_chars(self) -> None:
        assert _sanitize_name("read-file") == "read_file"
        assert _sanitize_name("my.tool.v2") == "my_tool_v2"

    def test_sanitize_name_handles_digit_prefix(self) -> None:
        assert _sanitize_name("123tool") == "tool_123tool"

    def test_sanitize_name_empty(self) -> None:
        assert _sanitize_name("") == "unnamed_tool"

    def test_format_result_success(self) -> None:
        r = ToolExecutionResult(tool_name="t", success=True, result={"data": 42}, duration_ms=10)
        text = _format_result(r)
        assert "42" in text

    def test_format_result_error(self) -> None:
        r = ToolExecutionResult(tool_name="t", success=False, error="Failed", duration_ms=10)
        text = _format_result(r)
        assert "Error" in text
        assert "Failed" in text

    def test_format_result_string(self) -> None:
        r = ToolExecutionResult(tool_name="t", success=True, result="hello", duration_ms=10)
        text = _format_result(r)
        assert text == "hello"

    def test_format_result_none(self) -> None:
        r = ToolExecutionResult(tool_name="t", success=True, result=None, duration_ms=10)
        text = _format_result(r)
        assert "OK" in text or "no output" in text.lower()

    def test_bridge_optional_params_get_defaults(self) -> None:
        manager = _make_mock_tool_manager()
        tool_def = ToolDefinition(
            name="tool_with_opt",
            description="Has optional params",
            input_schema={
                "type": "object",
                "properties": {
                    "required_param": {"type": "string"},
                    "optional_int": {"type": "integer", "default": 42},
                    "optional_str": {"type": "string"},
                },
                "required": ["required_param"],
            },
        )
        fn = bridge_single_tool(tool_def, manager)
        assert fn.__kwdefaults__["optional_int"] == 42
        assert fn.__kwdefaults__["optional_str"] == ""  # type default

    def test_bridge_type_annotations(self) -> None:
        manager = _make_mock_tool_manager()
        tool_def = ToolDefinition(
            name="typed_tool",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "count": {"type": "integer"},
                    "rate": {"type": "number"},
                    "active": {"type": "boolean"},
                    "data": {"type": "object"},
                    "items": {"type": "array"},
                },
                "required": ["name"],
            },
        )
        fn = bridge_single_tool(tool_def, manager)
        assert fn.__annotations__["name"] is str
        assert fn.__annotations__["count"] is int
        assert fn.__annotations__["rate"] is float
        assert fn.__annotations__["active"] is bool
        assert fn.__annotations__["data"] is dict
        assert fn.__annotations__["items"] is list


# ===================================================================
# AC4 — Multi-step reasoning works (implicit via ADK, tested via task queue)
# ===================================================================

class TestAC4_MultiStepReasoning:
    """Multi-step reasoning — ADK handles internally; we test task routing."""

    def test_task_priority_ordering(self) -> None:
        from evion.agent.loop import _Task

        critical = _Task(input_text="urgent", event=Command(source="cli", raw_input="urgent", priority=Priority.critical), sequence=2)
        normal = _Task(input_text="normal", event=Command(source="cli", raw_input="normal"), sequence=1)

        assert critical < normal  # lower priority_num = higher priority

    def test_task_same_priority_fifo(self) -> None:
        from evion.agent.loop import _Task

        t1 = _Task(input_text="first", event=Command(source="cli", raw_input="first"), sequence=1)
        t2 = _Task(input_text="second", event=Command(source="cli", raw_input="second"), sequence=2)

        assert t1 < t2  # same priority, earlier sequence wins

    def test_priority_queue_order(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import _Task

            q: asyncio.PriorityQueue[_Task] = asyncio.PriorityQueue()

            low = _Task(input_text="low", event=Command(source="cli", raw_input="low", priority=Priority.low), sequence=1)
            high = _Task(input_text="high", event=Command(source="cli", raw_input="high", priority=Priority.high), sequence=2)
            critical = _Task(input_text="critical", event=Command(source="cli", raw_input="critical", priority=Priority.critical), sequence=3)

            await q.put(low)
            await q.put(high)
            await q.put(critical)

            first = await q.get()
            second = await q.get()
            third = await q.get()

            assert first.input_text == "critical"
            assert second.input_text == "high"
            assert third.input_text == "low"

        asyncio.run(_test())


# ===================================================================
# AC5 — Agent retries with different approach when a tool fails
# (ADK handles this internally; reflection retries tested in AC6)
# ===================================================================

class TestAC5_RetryBehavior:
    """Agent retries — reflection retries on unsolved tasks."""

    def test_reflection_retry_context_formatting(self) -> None:
        result = ReflectionResult(
            solved=False,
            confidence=0.2,
            issues=["Tool returned error", "Insufficient data"],
            learning="Try using a different API endpoint",
        )
        ctx = format_reflection_context(result)
        assert "Previous Attempt" in ctx
        assert "Solved: False" in ctx
        assert "Tool returned error" in ctx
        assert "different approach" in ctx.lower()

    def test_max_retries_configurable(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager, max_reflection_retries=1)
        assert agent._max_retries == 1


# ===================================================================
# AC6 — Self-reflection evaluates whether the task was actually solved
# ===================================================================

class TestAC6_SelfReflection:
    """Self-reflection evaluates whether the task was actually solved."""

    def test_reflection_result_model(self) -> None:
        r = ReflectionResult(
            solved=True,
            confidence=0.9,
            issues=[],
            learning="Use --verbose for better output",
        )
        assert r.solved is True
        assert r.confidence == 0.9
        assert r.learning == "Use --verbose for better output"
        dumped = r.model_dump()
        assert "solved" in dumped
        assert "confidence" in dumped

    def test_reflection_result_defaults(self) -> None:
        r = ReflectionResult()
        assert r.solved is False
        assert r.confidence == 0.0
        assert r.issues == []
        assert r.learning == ""
        assert r.raw_response == ""

    def test_heuristic_reflection_nonempty_response(self) -> None:
        async def _test() -> None:
            result = await run_reflection(
                task="What is 2+2?",
                response="The answer is 4.",
            )
            assert result.solved is True
            assert result.confidence > 0

        asyncio.run(_test())

    def test_heuristic_reflection_empty_response(self) -> None:
        async def _test() -> None:
            result = await run_reflection(task="Do something", response="")
            assert result.solved is False
            assert result.confidence <= 0.2

        asyncio.run(_test())

    def test_heuristic_reflection_whitespace_response(self) -> None:
        async def _test() -> None:
            result = await run_reflection(task="Do something", response="   \n  ")
            assert result.solved is False

        asyncio.run(_test())

    def test_reflection_with_llm_call(self) -> None:
        async def _test() -> None:
            async def fake_llm(prompt: str) -> str:
                return json.dumps({
                    "solved": True,
                    "confidence": 0.95,
                    "issues": [],
                    "learning": "Worked perfectly",
                })

            result = await run_reflection(
                task="Build X",
                response="X is built.",
                llm_call=fake_llm,
            )
            assert result.solved is True
            assert result.confidence == 0.95
            assert result.learning == "Worked perfectly"

        asyncio.run(_test())

    def test_reflection_with_llm_call_markdown_fenced(self) -> None:
        async def _test() -> None:
            async def fake_llm(prompt: str) -> str:
                return "```json\n" + json.dumps({
                    "solved": False,
                    "confidence": 0.3,
                    "issues": ["Missing step"],
                    "learning": "",
                }) + "\n```"

            result = await run_reflection(
                task="Deploy Y",
                response="Partial deploy.",
                llm_call=fake_llm,
            )
            assert result.solved is False
            assert "Missing step" in result.issues

        asyncio.run(_test())

    def test_reflection_llm_failure_falls_back_to_heuristic(self) -> None:
        async def _test() -> None:
            async def failing_llm(prompt: str) -> str:
                raise RuntimeError("API down")

            result = await run_reflection(
                task="Do X",
                response="Here is the result.",
                llm_call=failing_llm,
            )
            # Should not crash — falls back to heuristic
            assert isinstance(result, ReflectionResult)
            assert result.solved is True  # heuristic for non-empty

        asyncio.run(_test())

    def test_parse_reflection_json_valid(self) -> None:
        raw = json.dumps({"solved": True, "confidence": 0.8, "issues": [], "learning": "OK"})
        result = _parse_reflection_json(raw)
        assert result.solved is True
        assert result.confidence == 0.8

    def test_parse_reflection_json_invalid(self) -> None:
        result = _parse_reflection_json("not json at all")
        assert result.solved is False
        assert "Could not parse" in result.issues[0]

    def test_parse_reflection_json_markdown_fenced(self) -> None:
        raw = '```json\n{"solved": true, "confidence": 0.9, "issues": [], "learning": "yes"}\n```'
        result = _parse_reflection_json(raw)
        assert result.solved is True

    def test_format_reflection_context(self) -> None:
        r = ReflectionResult(
            solved=False,
            confidence=0.2,
            issues=["Error in step 1"],
            learning="Use fallback method",
        )
        ctx = format_reflection_context(r)
        assert "Previous Attempt" in ctx
        assert "Solved: False" in ctx
        assert "Confidence: 0.20" in ctx
        assert "Error in step 1" in ctx
        assert "Use fallback method" in ctx
        assert "different approach" in ctx.lower()

    def test_format_reflection_context_no_issues(self) -> None:
        r = ReflectionResult(solved=True, confidence=0.9)
        ctx = format_reflection_context(r)
        assert "Solved: True" in ctx


# ===================================================================
# AC7 — Conversation context maintained across turns
# ===================================================================

class TestAC7_SessionManagement:
    """Conversation context is maintained across turns."""

    def test_session_manager_creation(self) -> None:
        from evion.agent.session import SessionManager

        sm = SessionManager()
        assert sm.app_name == "evion"
        assert sm.service is not None

    def test_session_manager_custom_app_name(self) -> None:
        from evion.agent.session import SessionManager

        sm = SessionManager(app_name="test_app")
        assert sm.app_name == "test_app"

    def test_get_or_create_session(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            session = await sm.get_or_create("user1", "thread1")
            assert session is not None
            assert session.id is not None

        asyncio.run(_test())

    def test_get_or_create_idempotent(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            s1 = await sm.get_or_create("user1", "thread1")
            s2 = await sm.get_or_create("user1", "thread1")
            assert s1.id == s2.id  # same session returned

        asyncio.run(_test())

    def test_different_threads_get_different_sessions(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            s1 = await sm.get_or_create("user1", "thread1")
            s2 = await sm.get_or_create("user1", "thread2")
            assert s1.id != s2.id

        asyncio.run(_test())

    def test_reset_creates_new_session(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            s1 = await sm.get_or_create("user1", "main")
            s2 = await sm.reset("user1", "main")
            assert s1.id != s2.id  # fresh session

        asyncio.run(_test())

    def test_list_sessions(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            await sm.get_or_create("user1", "thread1")
            sessions = await sm.list_sessions("user1")
            assert len(sessions) >= 1

        asyncio.run(_test())

    def test_close_clears_tracking(self) -> None:
        async def _test() -> None:
            from evion.agent.session import SessionManager

            sm = SessionManager()
            await sm.get_or_create("user1", "main")
            await sm.close()
            assert len(sm._sessions) == 0

        asyncio.run(_test())

    def test_evion_agent_exposes_session_manager(self) -> None:
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager)
        assert agent.session_manager is not None


# ===================================================================
# AC8 — System prompt (instruction) includes dynamic context
# ===================================================================

class TestAC8_SystemPrompt:
    """System prompt (instruction) includes available tools and dynamic context."""

    def test_build_instruction_default(self) -> None:
        instruction = build_instruction()
        assert "Evion" in instruction
        assert "Behavioral Rules" in instruction
        assert "Date/Time" in instruction

    def test_build_instruction_with_personality(self) -> None:
        ctx = AgentContext(personality="Be extremely terse.")
        instruction = build_instruction(ctx)
        assert "extremely terse" in instruction

    def test_build_instruction_includes_datetime(self) -> None:
        instruction = build_instruction()
        assert "UTC" in instruction
        # Should include current date
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert now_str in instruction

    def test_build_instruction_with_recent_events(self) -> None:
        ctx = AgentContext(recent_events="User mentioned meeting at 3pm")
        instruction = build_instruction(ctx)
        assert "Recent Events" in instruction
        assert "meeting at 3pm" in instruction

    def test_build_instruction_with_memory_context(self) -> None:
        ctx = AgentContext(memory_context="User prefers dark mode")
        instruction = build_instruction(ctx)
        assert "Relevant Memory" in instruction
        assert "dark mode" in instruction

    def test_build_instruction_with_user_profile(self) -> None:
        ctx = AgentContext(user_profile="Software engineer, uses Python")
        instruction = build_instruction(ctx)
        assert "User Profile" in instruction
        assert "Python" in instruction

    def test_build_instruction_with_watchers(self) -> None:
        ctx = AgentContext(watchers_summary="Monitoring CPU > 90%")
        instruction = build_instruction(ctx)
        assert "Active Watchers" in instruction
        assert "CPU" in instruction

    def test_build_instruction_omits_empty_sections(self) -> None:
        ctx = AgentContext()  # all empty
        instruction = build_instruction(ctx)
        assert "Recent Events" not in instruction
        assert "Relevant Memory" not in instruction
        assert "User Profile" not in instruction
        assert "Active Watchers" not in instruction

    def test_build_instruction_includes_rules(self) -> None:
        instruction = build_instruction()
        assert "proactive" in instruction.lower()
        assert "clarification" in instruction.lower()
        assert "concise" in instruction.lower()

    def test_agent_context_slots(self) -> None:
        ctx = AgentContext(
            personality="test",
            recent_events="events",
            memory_context="memories",
            user_profile="profile",
            watchers_summary="watchers",
        )
        assert ctx.personality == "test"
        assert ctx.recent_events == "events"
        assert ctx.memory_context == "memories"
        assert ctx.user_profile == "profile"
        assert ctx.watchers_summary == "watchers"

    def test_templates_are_separate_constants(self) -> None:
        """Templates should be module-level constants, not buried in code."""
        import evion.agent.prompts as p
        assert hasattr(p, "_BASE_TEMPLATE")
        assert hasattr(p, "_RULES_TEMPLATE")
        assert hasattr(p, "_DATETIME_TEMPLATE")
        assert hasattr(p, "_EVENTS_TEMPLATE")
        assert hasattr(p, "_MEMORY_TEMPLATE")
        assert hasattr(p, "_USER_PROFILE_TEMPLATE")
        assert hasattr(p, "_WATCHERS_TEMPLATE")


# ===================================================================
# AC9 — Full reasoning trace is logged to state store
# ===================================================================

class TestAC9_ReasoningTrace:
    """Full reasoning trace is logged to state store."""

    def test_log_trace_structure(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent, _Task

            state = await _make_state(tmp_path)
            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager, state_store=state)

            task = _Task(
                input_text="test input",
                event=Command(source="cli", raw_input="test input"),
                sequence=1,
            )
            reflection = ReflectionResult(solved=True, confidence=0.8)

            await agent._log_trace(
                trace_id="trace-123",
                task=task,
                response="test response",
                adk_events=[],
                reflection=reflection,
                duration_ms=500,
                attempts=1,
            )

            trace = await state.kv_get("reasoning_traces", "trace-123")
            assert trace is not None
            assert trace["trace_id"] == "trace-123"
            assert trace["input"] == "test input"
            assert trace["response"] == "test response"
            assert trace["duration_ms"] == 500
            assert trace["attempts"] == 1
            assert trace["reflection"]["solved"] is True
            assert trace["event_type"] == "command"
            await state.close()

        asyncio.run(_test())

    def test_log_trace_without_state_store(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent, _Task

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager, state_store=None)

            task = _Task(
                input_text="test",
                event=Command(source="cli", raw_input="test"),
                sequence=1,
            )
            # Should not crash
            await agent._log_trace(
                trace_id="t1",
                task=task,
                response="r",
                adk_events=[],
                reflection=None,
                duration_ms=10,
                attempts=1,
            )

        asyncio.run(_test())


# ===================================================================
# AC10 — Agent publishes response via event bus (not directly to CLI)
# ===================================================================

class TestAC10_EventBusResponse:
    """Agent publishes response via event bus."""

    def test_outgoing_message_event_model(self) -> None:
        msg = OutgoingMessage(
            source="agent",
            channel="cli",
            recipient="user1",
            content="Hello!",
        )
        assert msg.event_type == "outgoing_message"
        assert msg.content == "Hello!"
        assert msg.channel == "cli"

    def test_response_channel_from_command(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Command(source="cli", raw_input="hi")
        channel = EvionAgent._get_response_channel(event)
        assert channel == "cli"

    def test_response_channel_from_connector_event(self) -> None:
        from evion.agent.loop import EvionAgent

        event = ConnectorEvent(
            source="telegram",
            connector_name="telegram",
            event_data={"text": "hi"},
        )
        channel = EvionAgent._get_response_channel(event)
        assert channel == "telegram"

    def test_response_channel_from_notification(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Notification(source="system", title="Alert", body="Something happened")
        channel = EvionAgent._get_response_channel(event)
        assert channel == "system"


# ===================================================================
# AC11 — Agent handles events from bus, not just user commands
# ===================================================================

class TestAC11_EventHandling:
    """Agent handles events from bus, not just user commands."""

    def test_extract_input_from_command(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Command(source="cli", raw_input="do something")
        text = EvionAgent._extract_input(event)
        assert text == "do something"

    def test_extract_input_from_connector_event(self) -> None:
        from evion.agent.loop import EvionAgent

        event = ConnectorEvent(
            source="telegram",
            connector_name="telegram",
            event_data={"text": "hello from telegram"},
        )
        text = EvionAgent._extract_input(event)
        assert "hello from telegram" in text

    def test_extract_input_from_watcher_alert(self) -> None:
        from evion.agent.loop import EvionAgent

        event = WatcherAlert(
            source="watcher",
            watcher_id="cpu_watch",
            condition="CPU > 90%",
            current_value=95,
        )
        text = EvionAgent._extract_input(event)
        assert "cpu_watch" in text
        assert "CPU > 90%" in text

    def test_extract_input_from_notification(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Notification(
            source="system",
            title="Server Down",
            body="Web server is unresponsive",
        )
        text = EvionAgent._extract_input(event)
        assert "Server Down" in text
        assert "unresponsive" in text

    def test_extract_input_unknown_event(self) -> None:
        from evion.agent.loop import EvionAgent

        event = ToolResult(
            source="agent",
            tool_name="terminal",
            success=True,
            result={},
        )
        text = EvionAgent._extract_input(event)
        assert text == ""

    def test_handle_event_queues_task(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            event = Command(source="cli", raw_input="test command")
            await agent._handle_event(event)
            assert agent._task_queue.qsize() == 1

        asyncio.run(_test())

    def test_handle_event_ignores_empty_input(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            # ToolResult produces empty input
            event = ToolResult(source="agent", tool_name="t", success=True)
            await agent._handle_event(event)
            assert agent._task_queue.qsize() == 0

        asyncio.run(_test())

    def test_get_user_id_from_metadata(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Command(
            source="cli",
            raw_input="hi",
            metadata={"user_id": "alice"},
        )
        assert EvionAgent._get_user_id(event) == "alice"

    def test_get_user_id_default(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Command(source="cli", raw_input="hi")
        assert EvionAgent._get_user_id(event) == "default"

    def test_get_thread_id_from_metadata(self) -> None:
        from evion.agent.loop import EvionAgent

        event = Command(
            source="cli",
            raw_input="hi",
            metadata={"thread_id": "chat-42"},
        )
        assert EvionAgent._get_thread_id(event) == "chat-42"


# ===================================================================
# AC12 — before_tool_call callback fires before every tool execution
# ===================================================================

class TestAC12_BeforeToolCallback:
    """before_tool_call callback fires before every tool execution."""

    def test_before_tool_callback_returns_none(self) -> None:
        """Default before_tool_callback allows execution (returns None)."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            result = await agent._before_tool_callback(
                mock_tool,
                {"command": "echo test"},
                mock_context,
            )
            assert result is None  # None = allow execution

        asyncio.run(_test())

    def test_before_tool_callback_is_async(self) -> None:
        """Callback must be async for ADK compatibility."""
        import inspect
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager)
        assert inspect.iscoroutinefunction(agent._before_tool_callback)


# ===================================================================
# AC13 — after_tool_call callback logs every tool result
# ===================================================================

class TestAC13_AfterToolCallback:
    """after_tool_call callback logs every tool result."""

    def test_after_tool_callback_returns_none(self) -> None:
        """Default after_tool_callback doesn't modify the result."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            result = await agent._after_tool_callback(
                mock_tool,
                {"command": "echo test"},
                mock_context,
                {"output": "test"},
            )
            assert result is None

        asyncio.run(_test())

    def test_after_tool_callback_logs_to_state_store(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            state = await _make_state(tmp_path)
            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager, state_store=state)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            await agent._after_tool_callback(
                mock_tool,
                {"command": "echo logged"},
                mock_context,
                {"stdout": "logged", "exit_code": 0},
            )

            # Check state store
            entries = await state.kv_list("agent_tool_calls")
            assert len(entries) >= 1
            logged = False
            for key, val in entries.items():
                if val.get("tool_name") == "terminal":
                    logged = True
                    assert val["args"]["command"] == "echo logged"
            assert logged
            await state.close()

        asyncio.run(_test())

    def test_after_tool_callback_publishes_tool_result_event(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            await agent._after_tool_callback(
                mock_tool,
                {"command": "echo test"},
                mock_context,
                {"stdout": "test"},
            )

            # Should have published a ToolResult event on the bus
            bus.publish.assert_called()
            call_args = bus.publish.call_args
            event = call_args[0][0]
            assert isinstance(event, ToolResult)
            assert event.tool_name == "terminal"
            assert event.success is True

        asyncio.run(_test())

    def test_after_tool_callback_detects_error_result(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            await agent._after_tool_callback(
                mock_tool,
                {"command": "bad cmd"},
                mock_context,
                {"error": "Command failed"},
            )

            bus.publish.assert_called()
            event = bus.publish.call_args[0][0]
            assert isinstance(event, ToolResult)
            assert event.success is False
            assert "Command failed" in event.error

        asyncio.run(_test())

    def test_after_tool_callback_is_async(self) -> None:
        import inspect
        from evion.agent.loop import EvionAgent

        bus = _make_mock_bus()
        manager = _make_mock_tool_manager()
        agent = EvionAgent(bus=bus, tool_manager=manager)
        assert inspect.iscoroutinefunction(agent._after_tool_callback)

    def test_after_tool_callback_no_state_store_no_crash(self) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent

            bus = _make_mock_bus()
            manager = _make_mock_tool_manager()
            agent = EvionAgent(bus=bus, tool_manager=manager, state_store=None)

            mock_tool = MagicMock()
            mock_tool.name = "terminal"
            mock_context = MagicMock()

            # Should not crash even without state store
            await agent._after_tool_callback(
                mock_tool,
                {"command": "test"},
                mock_context,
                {"result": "ok"},
            )

        asyncio.run(_test())


# ===================================================================
# Runtime Integration
# ===================================================================

class TestRuntimeIntegration:
    """EvionAgent integrates into Runtime lifecycle."""

    def test_agent_property_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime

        rt = Runtime()
        with pytest.raises(RuntimeError, match="agent"):
            _ = rt.agent

    def test_agent_config_in_root_config(self) -> None:
        from evion.core.config import Config, AgentConfig

        cfg = Config()
        assert isinstance(cfg.agent, AgentConfig)
        assert cfg.agent.model == "gemini-2.5-pro"

    def test_agent_config_in_all_exports(self) -> None:
        from evion.core import config
        assert "AgentConfig" in config.__all__


# ===================================================================
# Module Exports
# ===================================================================

class TestModuleExports:
    """Package __init__ re-exports all public names."""

    def test_agent_init_exports(self) -> None:
        from evion.agent import (
            EvionAgent,
            SessionManager,
            build_instruction,
            bridge_tools,
            ReflectionResult,
            run_reflection,
        )
        assert EvionAgent is not None
        assert SessionManager is not None
        assert build_instruction is not None
        assert bridge_tools is not None
        assert ReflectionResult is not None
        assert run_reflection is not None

    def test_loop_module_exports(self) -> None:
        from evion.agent import loop
        assert "EvionAgent" in loop.__all__

    def test_prompts_module_exports(self) -> None:
        from evion.agent import prompts
        assert "build_instruction" in prompts.__all__
        assert "AgentContext" in prompts.__all__

    def test_tool_bridge_module_exports(self) -> None:
        from evion.agent import tool_bridge
        assert "bridge_tools" in tool_bridge.__all__
        assert "bridge_single_tool" in tool_bridge.__all__

    def test_session_module_exports(self) -> None:
        from evion.agent import session
        assert "SessionManager" in session.__all__

    def test_reflection_module_exports(self) -> None:
        from evion.agent import reflection
        assert "ReflectionResult" in reflection.__all__
        assert "run_reflection" in reflection.__all__
        assert "format_reflection_context" in reflection.__all__


# ===================================================================
# Helper function tests
# ===================================================================

class TestHelperFunctions:
    """Test module-level helpers in loop.py."""

    def test_safe_truncate(self) -> None:
        from evion.agent.loop import _safe_truncate
        short = _safe_truncate("hello", max_len=10)
        assert short == "hello"
        long = _safe_truncate("a" * 300, max_len=200)
        assert len(long) == 201  # 200 + "…"

    def test_safe_serialize_primitives(self) -> None:
        from evion.agent.loop import _safe_serialize
        assert _safe_serialize(None) is None
        assert _safe_serialize(42) == 42
        assert _safe_serialize("text") == "text"
        assert _safe_serialize(True) is True
        assert _safe_serialize(3.14) == 3.14

    def test_safe_serialize_dict(self) -> None:
        from evion.agent.loop import _safe_serialize
        result = _safe_serialize({"a": 1, "b": {"c": 2}})
        assert result == {"a": 1, "b": {"c": 2}}

    def test_safe_serialize_list(self) -> None:
        from evion.agent.loop import _safe_serialize
        result = _safe_serialize([1, "two", {"three": 3}])
        assert result == [1, "two", {"three": 3}]

    def test_safe_serialize_non_serializable(self) -> None:
        from evion.agent.loop import _safe_serialize
        result = _safe_serialize(object())
        assert isinstance(result, str)  # falls back to str()

    def test_extract_response_empty_events(self) -> None:
        from evion.agent.loop import EvionAgent
        result = EvionAgent._extract_response([])
        assert result == ""


# ===================================================================
# Round 7 — Verify reviewer fixes B1, B2, S1, S2
# ===================================================================

class TestRound7_ReviewerFixes:
    """Verify builder fixes for reviewer issues from Round 5."""

    # -- B1: Stale "Future" comments removed from runtime.py --

    def test_b1_no_stale_future_comments_in_runtime(self) -> None:
        """runtime.py must not contain stale 'Future:' comments about
        functionality that is already implemented (agent init, shutdown)."""
        import inspect
        from evion.core import runtime as rt_module

        source = inspect.getsource(rt_module)
        # These specific stale comments should be gone:
        assert "Future: initialize agent" not in source
        assert "Future: shut down components in reverse order" not in source
        assert "Future: shut down tools, agent" not in source

    # -- B2: rebuild_tools() has docstring warning --

    def test_b2_rebuild_tools_docstring_warns_not_during_task(self) -> None:
        """rebuild_tools() docstring must warn about not calling during task."""
        from evion.agent.loop import EvionAgent

        doc = EvionAgent.rebuild_tools.__doc__
        assert doc is not None
        lower = doc.lower()
        # Should mention the constraint
        assert "not" in lower and ("task" in lower or "in-flight" in lower)

    # -- S1: _extract_response filters is_final_response=False --

    def test_s1_extract_response_filters_non_final_bool(self) -> None:
        """Events with is_final_response=False (bool) should be excluded."""
        from evion.agent.loop import EvionAgent

        # Event with is_final_response = False (should be filtered)
        non_final = MagicMock()
        non_final.content = MagicMock()
        non_final.content.parts = [MagicMock(text="intermediate")]
        non_final.author = "evion"
        non_final.is_final_response = False

        # Event with is_final_response = True (should be included)
        final = MagicMock()
        final.content = MagicMock()
        final.content.parts = [MagicMock(text="final answer")]
        final.author = "evion"
        final.is_final_response = True

        result = EvionAgent._extract_response([non_final, final])
        assert result == "final answer"
        assert "intermediate" not in result

    def test_s1_extract_response_filters_non_final_callable(self) -> None:
        """Events with is_final_response() returning False (callable) should be excluded."""
        from evion.agent.loop import EvionAgent

        # Event with is_final_response() returning False
        non_final = MagicMock()
        non_final.content = MagicMock()
        non_final.content.parts = [MagicMock(text="tool call content")]
        non_final.author = "evion"
        non_final.is_final_response = MagicMock(return_value=False)

        # Event with is_final_response() returning True
        final = MagicMock()
        final.content = MagicMock()
        final.content.parts = [MagicMock(text="proper response")]
        final.author = "evion"
        final.is_final_response = MagicMock(return_value=True)

        result = EvionAgent._extract_response([non_final, final])
        assert result == "proper response"
        assert "tool call" not in result

    def test_s1_extract_response_only_final_true_bool(self) -> None:
        """Only events with is_final_response=True (bool) pass through."""
        from evion.agent.loop import EvionAgent

        ev = MagicMock()
        ev.content = MagicMock()
        ev.content.parts = [MagicMock(text="yes")]
        ev.author = "evion"
        ev.is_final_response = True

        result = EvionAgent._extract_response([ev])
        assert result == "yes"

    def test_s1_extract_response_only_final_true_callable(self) -> None:
        """Only events with is_final_response() returning True pass through."""
        from evion.agent.loop import EvionAgent

        ev = MagicMock()
        ev.content = MagicMock()
        ev.content.parts = [MagicMock(text="yes")]
        ev.author = "evion"
        ev.is_final_response = MagicMock(return_value=True)

        result = EvionAgent._extract_response([ev])
        assert result == "yes"

    # -- S2: TODO comment for reflection llm_call --

    def test_s2_reflection_todo_comment_present(self) -> None:
        """loop.py should have a TODO comment about wiring llm_call for reflection."""
        import inspect
        from evion.agent import loop as loop_module

        source = inspect.getsource(loop_module)
        assert "TODO" in source
        assert "llm_call" in source
        assert "reflection" in source.lower()
