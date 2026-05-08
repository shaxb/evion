"""Evion agent loop — wraps Google ADK Agent with event bus integration.

``EvionAgent`` is the heart of Evion.  It:
- Creates an ADK ``Agent`` with Gemini and bridged tools.
- Listens on the event bus for ``Command``, ``ConnectorEvent``,
  ``WatcherAlert``, and ``Notification`` events.
- Queues incoming events as tasks with priority ordering.
- Processes tasks sequentially: rebuild instruction → run ADK → reflect.
- Publishes responses via the event bus.
- Logs full reasoning traces to the state store.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import structlog
from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types as genai_types

from evion.agent.prompts import AgentContext, build_instruction
from evion.agent.reflection import (
    ReflectionResult,
    format_reflection_context,
    run_reflection,
)
from evion.agent.session import SessionManager
from evion.agent.tool_bridge import bridge_tools
from evion.core.bus import EventBus
from evion.core.events import (
    ApprovalRequest,
    Command,
    ConnectorEvent,
    Event,
    Notification,
    OutgoingMessage,
    Priority,
    ToolResult,
    WatcherAlert,
)
from evion.memory.context import ContextBuilder
from evion.memory.profile import ProfileManager
from evion.tools.autonomy import AutonomyGate, GateDecision

__all__ = ["EvionAgent"]

logger = structlog.get_logger("evion.agent.loop")


# ---------------------------------------------------------------------------
# Priority → numeric (lower = higher priority)
# ---------------------------------------------------------------------------

_PRIORITY_ORDER: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "normal": 2,
    "low": 3,
}


class _Task:
    """Internal task wrapper for the priority queue."""

    __slots__ = ("priority_num", "sequence", "input_text", "event", "user_id", "thread_id")

    def __init__(
        self,
        *,
        input_text: str,
        event: Event,
        user_id: str = "default",
        thread_id: str = "main",
        sequence: int = 0,
    ) -> None:
        self.input_text = input_text
        self.event = event
        self.user_id = user_id
        self.thread_id = thread_id
        self.sequence = sequence
        self.priority_num = _PRIORITY_ORDER.get(event.priority.value, 2)

    def __lt__(self, other: _Task) -> bool:
        if self.priority_num != other.priority_num:
            return self.priority_num < other.priority_num
        return self.sequence < other.sequence


# ---------------------------------------------------------------------------
# EvionAgent
# ---------------------------------------------------------------------------

class EvionAgent:
    """Main agent — wraps ADK Agent with Evion's event bus integration.

    Usage::

        agent = EvionAgent(
            bus=bus,
            tool_manager=tool_manager,
            state_store=state_store,
            model="gemini-2.5-pro",
        )
        await agent.start()
        # ... events flow through the bus ...
        await agent.stop()
    """

    def __init__(
        self,
        *,
        bus: EventBus,
        tool_manager: Any,
        state_store: Any = None,
        model: str = "gemini-2.5-pro",
        temperature: float = 0.7,
        max_tokens: int = 8192,
        personality: str = "",
        max_reflection_retries: int = 3,
        context_builder: ContextBuilder | None = None,
        max_context_tokens: int = 4000,
        profile_manager: ProfileManager | None = None,
        autonomy_gate: AutonomyGate | None = None,
        watcher_manager: Any = None,
    ) -> None:
        self._bus = bus
        self._tool_manager = tool_manager
        self._state = state_store
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._personality = personality
        self._max_retries = max_reflection_retries
        self._context_builder = context_builder
        self._max_context_tokens = max_context_tokens
        self._profile_manager = profile_manager
        self._autonomy_gate = autonomy_gate
        self._watcher_manager = watcher_manager
        self._gate_blocked: set[str] = set()  # tool calls blocked by the gate

        self._session_mgr = SessionManager()
        self._adk_agent: Agent | None = None
        self._runner: Runner | None = None

        self._task_queue: asyncio.PriorityQueue[_Task] = asyncio.PriorityQueue()
        self._task_seq = 0
        self._processing_task: asyncio.Task | None = None
        self._running = False
        self._sub_ids: list[str] = []

    # -- Properties -----------------------------------------------------------

    @property
    def session_manager(self) -> SessionManager:
        """Return the session manager."""
        return self._session_mgr

    @property
    def adk_agent(self) -> Agent | None:
        """Return the underlying ADK Agent (None before start)."""
        return self._adk_agent

    @property
    def runner(self) -> Runner | None:
        """Return the ADK Runner (None before start)."""
        return self._runner

    @property
    def running(self) -> bool:
        """Whether the agent loop is running."""
        return self._running

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Initialize the ADK agent and start listening on the bus."""
        # 1. Bridge tools from ToolManager → ADK functions
        tool_defs = await self._tool_manager.get_available_tools()
        bridged = bridge_tools(tool_defs, self._tool_manager)

        # 2. Build the initial instruction
        ctx = AgentContext(personality=self._personality)
        instruction = build_instruction(ctx)

        # 3. Create the ADK Agent
        self._adk_agent = Agent(
            name="evion",
            model=self._model,
            instruction=instruction,
            tools=bridged,
            before_tool_callback=self._before_tool_callback,
            after_tool_callback=self._after_tool_callback,
            generate_content_config=genai_types.GenerateContentConfig(
                temperature=self._temperature,
                max_output_tokens=self._max_tokens,
            ),
        )

        # 4. Create the Runner
        self._runner = Runner(
            agent=self._adk_agent,
            app_name=self._session_mgr.app_name,
            session_service=self._session_mgr.service,
        )

        # 5. Subscribe to relevant events on the bus
        self._sub_ids.append(
            self._bus.subscribe(
                self._handle_event,
                event_types=["command", "connector_event", "watcher_alert", "notification"],
            )
        )

        # 6. Start the task processing loop
        self._running = True
        self._processing_task = asyncio.create_task(self._process_loop())

        logger.info(
            "agent_started",
            model=self._model,
            tools=len(bridged),
        )

    async def stop(self) -> None:
        """Stop the agent loop and clean up."""
        self._running = False

        # Unsubscribe from bus
        for sid in self._sub_ids:
            self._bus.unsubscribe(sid)
        self._sub_ids.clear()

        # Cancel the processing task
        if self._processing_task is not None:
            self._processing_task.cancel()
            try:
                await self._processing_task
            except asyncio.CancelledError:
                pass
            self._processing_task = None

        # Close sessions
        await self._session_mgr.close()

        logger.info("agent_stopped")

    async def rebuild_tools(self) -> None:
        """Rebuild the tool bridge (call when MCP servers change).

        .. warning::
            Must NOT be called while a task is being processed.
            The sequential ``_process_loop`` naturally prevents this —
            call ``rebuild_tools`` from outside the loop (e.g. after
            registering a new MCP server) when no task is in-flight.
        """
        if self._adk_agent is None:
            return

        tool_defs = await self._tool_manager.get_available_tools()
        bridged = bridge_tools(tool_defs, self._tool_manager)

        # ADK Agent's tools is a list — rebuild by creating a new agent
        ctx = AgentContext(personality=self._personality)
        instruction = build_instruction(ctx)

        self._adk_agent = Agent(
            name="evion",
            model=self._model,
            instruction=instruction,
            tools=bridged,
            before_tool_callback=self._before_tool_callback,
            after_tool_callback=self._after_tool_callback,
            generate_content_config=genai_types.GenerateContentConfig(
                temperature=self._temperature,
                max_output_tokens=self._max_tokens,
            ),
        )

        self._runner = Runner(
            agent=self._adk_agent,
            app_name=self._session_mgr.app_name,
            session_service=self._session_mgr.service,
        )

        logger.info("agent_tools_rebuilt", count=len(bridged))

    # -- Public task submission -----------------------------------------------

    async def submit(
        self,
        text: str,
        *,
        user_id: str = "default",
        thread_id: str = "main",
        priority: Priority = Priority.normal,
    ) -> None:
        """Submit a task to the agent directly (bypassing the event bus).

        Args:
            text: The user's input text.
            user_id: User identifier.
            thread_id: Conversation thread.
            priority: Task priority.
        """
        event = Command(
            source="direct",
            raw_input=text,
            priority=priority,
        )
        self._task_seq += 1
        task = _Task(
            input_text=text,
            event=event,
            user_id=user_id,
            thread_id=thread_id,
            sequence=self._task_seq,
        )
        await self._task_queue.put(task)

    # -- Event handler --------------------------------------------------------

    async def _handle_event(self, event: Event) -> None:
        """Route incoming bus events into the task queue."""
        input_text = self._extract_input(event)
        if not input_text:
            return

        self._task_seq += 1
        task = _Task(
            input_text=input_text,
            event=event,
            user_id=self._get_user_id(event),
            thread_id=self._get_thread_id(event),
            sequence=self._task_seq,
        )
        await self._task_queue.put(task)
        logger.debug(
            "task_queued",
            event_type=event.event_type,
            priority=event.priority.value,
            queue_size=self._task_queue.qsize(),
        )

    # -- Task processing loop -------------------------------------------------

    async def _process_loop(self) -> None:
        """Main loop — pulls tasks from the priority queue sequentially."""
        while self._running:
            try:
                task = await asyncio.wait_for(
                    self._task_queue.get(),
                    timeout=1.0,
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

            try:
                await self._process_task(task)
            except Exception:
                logger.error(
                    "task_processing_error",
                    input=task.input_text[:200],
                    exc_info=True,
                )

    async def _process_task(self, task: _Task) -> None:
        """Process a single task through ADK + reflection."""
        if self._runner is None or self._adk_agent is None:
            logger.warning("agent_not_initialized")
            return

        trace_id = str(uuid.uuid4())
        start_time = time.monotonic()

        logger.info(
            "task_started",
            trace_id=trace_id,
            input=task.input_text[:200],
            priority=task.event.priority.value,
        )

        # Rebuild instruction with fresh context (including memory)
        memory_context_str = ""
        if self._context_builder is not None:
            try:
                mem_ctx = await self._context_builder.build_context(
                    task.input_text,
                    max_tokens=self._max_context_tokens,
                )
                memory_context_str = mem_ctx.to_prompt()
                if mem_ctx.build_time_ms > 0:
                    logger.debug(
                        "memory_context_built",
                        trace_id=trace_id,
                        tokens=mem_ctx.total_tokens,
                        build_ms=mem_ctx.build_time_ms,
                    )
            except Exception:
                logger.warning("memory_context_error", trace_id=trace_id, exc_info=True)

        # Inject user profile context
        user_profile_str = ""
        if self._profile_manager is not None:
            try:
                user_profile_str = self._profile_manager.profile.to_prompt_context()
            except Exception:
                logger.warning("profile_context_error", trace_id=trace_id, exc_info=True)

        # Inject active watchers context
        watchers_str = ""
        if self._watcher_manager is not None:
            try:
                watchers_str = self._watcher_manager.build_watchers_summary()
            except Exception:
                logger.warning("watchers_context_error", trace_id=trace_id, exc_info=True)

        ctx = AgentContext(
            personality=self._personality,
            memory_context=memory_context_str,
            user_profile=user_profile_str,
            watchers_summary=watchers_str,
        )
        # Update instruction on the agent
        self._adk_agent.instruction = build_instruction(ctx)

        # Ensure session exists
        session = await self._session_mgr.get_or_create(
            task.user_id,
            task.thread_id,
        )

        # Run through ADK with optional reflection retries
        response_text = ""
        reflection: ReflectionResult | None = None
        attempt = 0

        while attempt <= self._max_retries:
            attempt += 1

            # Prepare input — include reflection context on retries
            input_text = task.input_text
            if reflection is not None and not reflection.solved:
                input_text += "\n\n" + format_reflection_context(reflection)

            # Run ADK
            adk_events = []
            try:
                content = genai_types.Content(
                    parts=[genai_types.Part(text=input_text)],
                    role="user",
                )
                async for adk_event in self._runner.run_async(
                    user_id=task.user_id,
                    session_id=session.id,
                    new_message=content,
                ):
                    adk_events.append(adk_event)
            except Exception:
                logger.error("adk_run_error", trace_id=trace_id, attempt=attempt, exc_info=True)
                response_text = "I encountered an error while processing your request. Please try again."
                break

            # Extract final response from ADK events
            response_text = self._extract_response(adk_events)

            # Run reflection
            # TODO: wire llm_call for proper reflection evaluation
            # (currently uses heuristic fallback — non-empty = solved)
            reflection = await run_reflection(
                task=task.input_text,
                response=response_text,
            )

            logger.info(
                "reflection_result",
                trace_id=trace_id,
                attempt=attempt,
                solved=reflection.solved,
                confidence=reflection.confidence,
            )

            if reflection.solved or attempt > self._max_retries:
                break

        duration_ms = int((time.monotonic() - start_time) * 1000)

        # Log the reasoning trace
        await self._log_trace(
            trace_id=trace_id,
            task=task,
            response=response_text,
            adk_events=adk_events,
            reflection=reflection,
            duration_ms=duration_ms,
            attempts=attempt,
        )

        # Post-task profile learning (lightweight, non-blocking)
        await self._maybe_learn_profile(task.input_text, response_text, trace_id)

        # Publish response via event bus
        await self._bus.publish(OutgoingMessage(
            source="agent",
            channel=self._get_response_channel(task.event),
            recipient=task.user_id,
            content=response_text,
            priority=task.event.priority,
        ))

        logger.info(
            "task_completed",
            trace_id=trace_id,
            duration_ms=duration_ms,
            attempts=attempt,
            response_length=len(response_text),
        )

    # -- Profile learning -----------------------------------------------------

    async def _maybe_learn_profile(
        self,
        user_input: str,
        agent_response: str,
        trace_id: str,
    ) -> None:
        """Post-task profile learning — checks for explicit profile cues.

        This is a lightweight heuristic pass (no LLM call) that detects:
        - Explicit "remember" directives (e.g. "Remember my timezone is UTC+5")
        - Corrections (e.g. "No, be more concise")
        - Identity info (e.g. "My name is Ahmed")

        Future iterations can add an LLM call for implicit pattern learning.
        """
        if self._profile_manager is None:
            return

        profile = self._profile_manager.profile
        text_lower = user_input.lower().strip()
        updated = False

        # 1. Explicit "remember" directives
        remember_prefixes = [
            "remember that ",
            "remember: ",
            "remember my ",
            "remember i ",
            "note that ",
            "keep in mind ",
        ]
        for prefix in remember_prefixes:
            if text_lower.startswith(prefix):
                fact = user_input[len(prefix):].strip()
                if fact:
                    updated = self._apply_explicit_update(profile, fact) or updated
                break

        # 2. Identity cues ("my name is ...", "my timezone is ...", etc.)
        # Ordered most-specific first to avoid shadowing.
        identity_patterns = [
            ("my name is ", "name"),
            ("call me ", "name"),
            ("my timezone is ", "timezone"),
            ("i live in ", "location"),
            ("i'm from ", "location"),
            ("i speak ", "language"),
            ("my language is ", "language"),
        ]
        for pattern, field in identity_patterns:
            if text_lower.startswith(pattern):
                value = user_input[len(pattern):].strip().rstrip(".!?,;")
                if value:
                    profile.set_identity(**{field: value})
                    updated = True
                    logger.debug(
                        "profile_identity_learned",
                        trace_id=trace_id,
                        field=field,
                        value=value,
                    )
                break

        # 3. Correction detection
        # Prefix cues use startswith; specific keyword cues use substring.
        correction_prefix_cues = [
            "no, ",
            "don't do that",
            "i said ",
            "that's wrong",
        ]
        correction_substring_cues = [
            "be more concise",
            "be more verbose",
            "be more detailed",
            "too verbose",
            "too long",
            "too short",
        ]
        correction_matched = False
        for cue in correction_prefix_cues:
            if text_lower.startswith(cue):
                correction_matched = True
                break
        if not correction_matched:
            for cue in correction_substring_cues:
                if cue in text_lower:
                    correction_matched = True
                    break
        # "i meant " is only a correction when followed by a corrective
        # word (e.g. "i meant concise", "i meant shorter"), not general
        # intent like "i meant to ask you".
        if not correction_matched and text_lower.startswith("i meant "):
            _correction_keywords = [
                "concise", "verbose", "shorter", "longer", "brief",
                "detailed", "less", "more", "not",
            ]
            rest = text_lower[len("i meant "):]
            if any(rest.startswith(kw) for kw in _correction_keywords):
                correction_matched = True
        if correction_matched:
            profile.add_correction(
                original_behavior=f"Agent response to: {user_input[:80]}",
                correction=user_input.strip(),
            )
            updated = True

            # Special case: style corrections
            if "concise" in text_lower or "too long" in text_lower or "too verbose" in text_lower:
                profile.response_style = "concise"
            elif "verbose" in text_lower or "too short" in text_lower or "more detail" in text_lower:
                profile.response_style = "verbose"

            logger.debug(
                "profile_correction_learned",
                trace_id=trace_id,
                correction=user_input[:100],
            )

        # 4. Preference cues (startswith — consistent with identity cues)
        preference_cues = [
            ("i prefer ", None),
            ("i like ", None),
            ("i'm interested in ", "topic"),
        ]
        for cue, cue_type in preference_cues:
            if text_lower.startswith(cue):
                value = user_input[len(cue):].strip().rstrip(".!?,;")
                if value:
                    if cue_type == "topic":
                        profile.add_topic(value)
                    else:
                        profile.custom[f"preference_{value[:30]}"] = value
                    updated = True
                    logger.debug(
                        "profile_preference_learned",
                        trace_id=trace_id,
                        value=value[:50],
                    )
                break

        if updated:
            try:
                await self._profile_manager.save()
                logger.info(
                    "profile_updated",
                    trace_id=trace_id,
                    name=profile.name or "(unnamed)",
                )
            except Exception:
                logger.warning("profile_save_error", trace_id=trace_id, exc_info=True)

    @staticmethod
    def _apply_explicit_update(profile: Any, fact: str) -> bool:
        """Apply an explicit 'remember ...' fact to the profile.

        Returns True if the profile was actually updated.
        """
        fact_lower = fact.lower()

        # Try to parse "X is Y" patterns
        for sep in (" is ", " = "):
            if sep in fact_lower:
                key_part, _, value = fact.partition(sep)
                key = key_part.strip().lower()
                value = value.strip()

                identity_map = {
                    "my name": "name",
                    "my timezone": "timezone",
                    "my language": "language",
                    "my location": "location",
                    "name": "name",
                    "timezone": "timezone",
                    "language": "language",
                    "location": "location",
                }

                if key in identity_map:
                    profile.set_identity(**{identity_map[key]: value})
                    return True

                # Store as custom fact
                profile.custom[key] = value
                return True

        # Fall back to storing the whole fact as a custom entry
        profile.custom[f"fact_{fact[:30]}"] = fact
        return True

    # -- ADK callbacks --------------------------------------------------------

    async def _before_tool_callback(
        self,
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict | None:
        """Called before every tool execution.

        The Autonomy Gate classifies the action and decides:
        - auto-approve (return None → ADK proceeds)
        - ask user (pause, publish approval request, wait)
        - reject / timeout (return error dict → ADK sees it)
        """
        tool_name = getattr(tool, "name", str(tool))
        logger.info(
            "before_tool_call",
            tool_name=tool_name,
            args=_safe_truncate(args),
        )

        if self._autonomy_gate is None:
            return None

        result = await self._autonomy_gate.check(tool_name, args)

        if result.decision == GateDecision.approved:
            return None  # ADK proceeds

        if result.decision == GateDecision.ask_user:
            # Create approval request and wait for user
            request_id = str(uuid.uuid4())
            approval_event = self._autonomy_gate.request_approval(
                request_id, tool_name, args, result.classification,
            )

            # Publish approval request on the bus
            await self._bus.publish(ApprovalRequest(
                source="autonomy_gate",
                request_id=request_id,
                tool_name=tool_name,
                params_summary=AutonomyGate._summarize_params(args),
                risk_level=result.classification.risk.value,
                category=result.classification.category.value,
                reason=result.reason,
                priority=Priority.high,
            ))

            try:
                await asyncio.wait_for(
                    approval_event.wait(),
                    timeout=self._autonomy_gate.approval_timeout,
                )
                pending = self._autonomy_gate.get_pending(request_id)
                self._autonomy_gate.cleanup_pending(request_id)

                if pending and pending.approved:
                    await self._autonomy_gate.record_approval(
                        tool_name, result.classification.category,
                    )
                    logger.info("tool_approved_by_user", tool_name=tool_name)
                    return None  # ADK proceeds
                else:
                    await self._autonomy_gate.record_rejection(
                        tool_name, result.classification.category,
                    )
                    logger.info("tool_rejected_by_user", tool_name=tool_name)
                    self._gate_blocked.add(tool_name)
                    return {
                        "error": (
                            f"Action rejected by user: {tool_name} "
                            f"({result.reason})"
                        ),
                    }
            except asyncio.TimeoutError:
                self._autonomy_gate.cleanup_pending(request_id)
                await self._autonomy_gate.record_timeout(
                    tool_name, result.classification.category,
                )
                logger.info("tool_approval_timed_out", tool_name=tool_name)
                self._gate_blocked.add(tool_name)
                return {
                    "error": (
                        f"Approval timed out for: {tool_name}. "
                        "Action skipped."
                    ),
                }

        # GateDecision.rejected (shouldn't happen in normal flow)
        self._gate_blocked.add(tool_name)
        return {"error": f"Action blocked: {result.reason}"}

    async def _after_tool_callback(
        self,
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
        result: dict,
    ) -> dict | None:
        """Called after every tool execution — logs the result and updates trust.

        Returns:
            ``None`` to keep the original result, or a ``dict`` to override.
        """
        tool_name = getattr(tool, "name", str(tool))
        logger.info(
            "after_tool_call",
            tool_name=tool_name,
            result_preview=_safe_truncate(result),
        )

        # Update trust based on tool execution outcome
        if self._autonomy_gate is not None:
            # Skip if the gate already handled this action (rejected/timed-out)
            if tool_name in self._gate_blocked:
                self._gate_blocked.discard(tool_name)
            else:
                is_error = isinstance(result, dict) and result.get("error")
                if is_error:
                    classification = self._autonomy_gate.classify(tool_name, args)
                    await self._autonomy_gate.record_error(
                        tool_name, classification.category,
                    )
                else:
                    await self._autonomy_gate.record_auto_success(tool_name)

        # Log to state store
        if self._state is not None:
            try:
                await self._state.kv_set(
                    "agent_tool_calls",
                    f"call_{uuid.uuid4()}",
                    {
                        "tool_name": tool_name,
                        "args": _safe_serialize(args),
                        "result": _safe_serialize(result),
                        "timestamp": time.time(),
                    },
                )
            except Exception:
                logger.debug("tool_call_log_failed", exc_info=True)

        # Publish ToolResult event on the bus
        try:
            success = True
            error = None
            if isinstance(result, dict) and result.get("error"):
                success = False
                error = str(result["error"])

            await self._bus.publish(ToolResult(
                source="agent",
                tool_name=tool_name,
                success=success,
                result=_safe_serialize(result),
                error=error,
            ))
        except Exception:
            logger.debug("tool_result_publish_failed", exc_info=True)

        return None

    # -- Helper methods -------------------------------------------------------

    @staticmethod
    def _extract_input(event: Event) -> str:
        """Pull the text input from various event types."""
        if isinstance(event, Command):
            return event.raw_input
        if isinstance(event, ConnectorEvent):
            data = event.event_data
            return data.get("text", data.get("message", json.dumps(data, default=str)))
        if isinstance(event, WatcherAlert):
            return (
                f"Watcher alert: {event.condition} "
                f"(watcher_id={event.watcher_id}, value={event.current_value})"
            )
        if isinstance(event, Notification):
            return f"{event.title}: {event.body}"
        return ""

    @staticmethod
    def _get_user_id(event: Event) -> str:
        """Determine user ID from an event."""
        return event.metadata.get("user_id", "default")

    @staticmethod
    def _get_thread_id(event: Event) -> str:
        """Determine thread ID from an event."""
        return event.metadata.get("thread_id", "main")

    @staticmethod
    def _get_response_channel(event: Event) -> str:
        """Determine which channel to respond on."""
        if isinstance(event, Command):
            return event.metadata.get("channel", "cli")
        if isinstance(event, ConnectorEvent):
            return event.connector_name
        return "system"

    @staticmethod
    def _extract_response(adk_events: list) -> str:
        """Extract the final text response from ADK events."""
        # ADK events come as a stream; the final response is the last
        # event with content authored by the model (author="evion").
        texts: list[str] = []

        for ev in adk_events:
            if not hasattr(ev, "content") or ev.content is None:
                continue
            # Only model-authored content (not user, not tool)
            if hasattr(ev, "author") and ev.author != "evion":
                continue
            if not hasattr(ev, "is_final_response"):
                continue
            # Only include the final response, not intermediate tool-call content
            if callable(ev.is_final_response):
                if not ev.is_final_response():
                    continue
            elif not ev.is_final_response:
                continue
            for part in (ev.content.parts or []):
                if hasattr(part, "text") and part.text:
                    texts.append(part.text)

        return "\n".join(texts) if texts else ""

    async def _log_trace(
        self,
        *,
        trace_id: str,
        task: _Task,
        response: str,
        adk_events: list,
        reflection: ReflectionResult | None,
        duration_ms: int,
        attempts: int,
    ) -> None:
        """Store the full reasoning trace in the state store."""
        if self._state is None:
            return

        # Extract tool calls from ADK events
        tool_calls: list[dict] = []
        for ev in adk_events:
            if not hasattr(ev, "content") or ev.content is None:
                continue
            for part in (ev.content.parts or []):
                if hasattr(part, "function_call") and part.function_call is not None:
                    tool_calls.append({
                        "name": part.function_call.name,
                        "args": _safe_serialize(part.function_call.args),
                    })
                if hasattr(part, "function_response") and part.function_response is not None:
                    tool_calls.append({
                        "name": part.function_response.name,
                        "response": _safe_serialize(part.function_response.response),
                    })

        trace = {
            "trace_id": trace_id,
            "input": task.input_text,
            "event_type": task.event.event_type,
            "priority": task.event.priority.value,
            "response": response,
            "tool_calls": tool_calls,
            "reflection": reflection.model_dump() if reflection else None,
            "duration_ms": duration_ms,
            "attempts": attempts,
            "timestamp": time.time(),
        }

        try:
            await self._state.kv_set("reasoning_traces", trace_id, trace)
        except Exception:
            logger.warning("trace_log_failed", trace_id=trace_id, exc_info=True)


# ---------------------------------------------------------------------------
# Module-level helpers
# ---------------------------------------------------------------------------

def _safe_truncate(obj: Any, max_len: int = 200) -> str:
    """Truncate an object's repr for logging."""
    s = str(obj)
    return s[:max_len] + "…" if len(s) > max_len else s


def _safe_serialize(obj: Any) -> Any:
    """Serialize an object for JSON storage, falling back to str."""
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {k: _safe_serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe_serialize(v) for v in obj]
    try:
        json.dumps(obj)
        return obj
    except (TypeError, ValueError):
        return str(obj)
