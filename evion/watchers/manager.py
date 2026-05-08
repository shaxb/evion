"""Watcher manager — runtime condition monitors with proactive alerting.

Watchers are user-defined conditions that poll tool results at configured
intervals and fire alerts when conditions are met.  They persist across
restarts via the state store's key-value layer.
"""

from __future__ import annotations

import ast
import asyncio
import operator as op_mod
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.core.bus import EventBus
from evion.core.events import Notification, Priority, WatcherAlert
from evion.tools.manager import ToolManager

__all__ = [
    "WatcherManager",
    "Watcher",
    "WatcherDefinition",
    "CheckDefinition",
    "VariableSource",
]

logger = structlog.get_logger("evion.watchers.manager")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _new_id() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Safe expression evaluator (arithmetic only)
# ---------------------------------------------------------------------------

_SAFE_BIN_OPS: dict[type, Any] = {
    ast.Add: op_mod.add,
    ast.Sub: op_mod.sub,
    ast.Mult: op_mod.mul,
    ast.Div: op_mod.truediv,
}

_SAFE_UNARY_OPS: dict[type, Any] = {
    ast.USub: op_mod.neg,
    ast.UAdd: op_mod.pos,
}


def safe_eval(expr: str, variables: dict[str, float] | None = None) -> float:
    """Evaluate a simple arithmetic expression with optional variable substitution.

    Only allows: numeric literals, ``+``, ``-``, ``*``, ``/``, parentheses,
    and variable names (looked up in *variables*).  Raises ``ValueError``
    for anything else.
    """
    variables = variables or {}
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid expression: {expr}") from exc

    def _eval_node(node: ast.expr) -> float:
        if isinstance(node, ast.Expression):
            return _eval_node(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.Name):
            if node.id not in variables:
                raise ValueError(f"Unknown variable in expression: {node.id}")
            return float(variables[node.id])
        if isinstance(node, ast.BinOp):
            fn = _SAFE_BIN_OPS.get(type(node.op))
            if fn is None:
                raise ValueError(f"Unsupported operator: {type(node.op).__name__}")
            return fn(_eval_node(node.left), _eval_node(node.right))
        if isinstance(node, ast.UnaryOp):
            fn = _SAFE_UNARY_OPS.get(type(node.op))
            if fn is None:
                raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")
            return fn(_eval_node(node.operand))
        raise ValueError(f"Unsafe expression element: {type(node).__name__}")

    return _eval_node(tree)


# ---------------------------------------------------------------------------
# Comparison operators
# ---------------------------------------------------------------------------

_OPERATORS: dict[str, Any] = {
    "gt": op_mod.gt,
    "lt": op_mod.lt,
    "gte": op_mod.ge,
    "lte": op_mod.le,
    "eq": op_mod.eq,
    "ne": op_mod.ne,
}


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class VariableSource(BaseModel):
    """Source for a dynamic threshold variable — resolved via a tool call."""

    tool: str = Field(description="Tool to call to get the variable value")
    tool_params: dict[str, Any] = Field(default_factory=dict)
    result_field: str = Field(
        default="",
        description="Dot-path to extract the numeric value from tool result",
    )


class CheckDefinition(BaseModel):
    """Structured check definition for a watcher.

    The check calls *tool* with *tool_params*, extracts a numeric value
    via *result_field*, then compares it against *threshold* using *operator*.
    The threshold may reference variables resolved from other tool calls.
    """

    tool: str = Field(description="Tool to call for the current value")
    tool_params: dict[str, Any] = Field(default_factory=dict)
    result_field: str = Field(
        default="",
        description="Dot-path to extract numeric value from tool result",
    )
    operator: str = Field(description="Comparison operator: gt, lt, gte, lte, eq, ne")
    threshold: str = Field(
        description="Threshold — numeric literal or arithmetic expression with variable names",
    )
    variables: dict[str, VariableSource] = Field(
        default_factory=dict,
        description="Variable definitions for dynamic threshold expressions",
    )


class WatcherDefinition(BaseModel):
    """Creation request for a new watcher."""

    name: str = Field(description="Human-readable name")
    condition: str = Field(description="Human-readable condition description")
    check_fn: CheckDefinition
    interval_seconds: int = Field(default=60, description="Polling interval in seconds")
    action_on_trigger: str = Field(
        default="notify_user",
        description="Action on trigger: notify_user, run_action_chain, publish_event",
    )
    mode: str = Field(default="one_shot", description="Mode: one_shot or persistent")
    expires_at: datetime | None = Field(default=None, description="Optional expiry time")


class Watcher(BaseModel):
    """Full watcher with runtime state — persisted to the state store."""

    id: str = Field(default_factory=_new_id)
    name: str
    condition: str
    check_fn: CheckDefinition
    interval_seconds: int = 60
    action_on_trigger: str = "notify_user"
    mode: str = "one_shot"
    status: str = Field(default="active", description="active, paused, triggered, expired, cancelled")
    created_at: datetime = Field(default_factory=_utcnow)
    expires_at: datetime | None = None
    last_checked: datetime | None = None
    fire_count: int = 0
    consecutive_failures: int = 0


# ---------------------------------------------------------------------------
# Value extraction
# ---------------------------------------------------------------------------

def extract_value(raw: Any, field: str) -> float:
    """Extract a numeric value from a tool result.

    If *field* is set, traverse the result using a dot-separated path.
    Otherwise try to convert the result directly.
    """
    if field:
        val: Any = raw
        for part in field.split("."):
            if isinstance(val, dict):
                if part not in val:
                    raise ValueError(f"Field '{part}' not found in result: {list(val.keys())}")
                val = val[part]
            elif isinstance(val, (list, tuple)) and part.isdigit():
                val = val[int(part)]
            else:
                raise ValueError(f"Cannot traverse '{part}' in {type(val).__name__}")
        return float(val)

    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        return float(raw)
    if isinstance(raw, dict) and "result" in raw:
        return float(raw["result"])
    raise ValueError(f"Cannot convert tool result to float: {type(raw).__name__}")


# ---------------------------------------------------------------------------
# WatcherManager
# ---------------------------------------------------------------------------

_KV_NAMESPACE = "watchers"


class WatcherManager:
    """Manages watcher lifecycle, polling, and alert publishing.

    Usage::

        mgr = WatcherManager(state_store=store, tool_manager=tools, bus=bus)
        await mgr.start()       # loads persisted watchers, starts check loop
        wid = await mgr.create_watcher(definition)
        await mgr.stop()
    """

    def __init__(
        self,
        *,
        state_store: Any,
        tool_manager: ToolManager,
        bus: EventBus,
        default_interval: int = 60,
        max_consecutive_failures: int = 3,
    ) -> None:
        self._state = state_store
        self._tools = tool_manager
        self._bus = bus
        self._default_interval = default_interval
        self._max_failures = max_consecutive_failures

        self._watchers: dict[str, Watcher] = {}
        self._loop_task: asyncio.Task | None = None
        self._running = False

    @property
    def watchers(self) -> dict[str, Watcher]:
        """Read-only view of all watchers."""
        return dict(self._watchers)

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Load persisted watchers and start the check loop."""
        await self._load()
        self._running = True
        self._loop_task = asyncio.create_task(self._check_loop())
        logger.info("watcher_manager_started", watcher_count=len(self._watchers))

    async def stop(self) -> None:
        """Stop the check loop."""
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
            self._loop_task = None
        logger.info("watcher_manager_stopped")

    # -- CRUD -----------------------------------------------------------------

    async def create_watcher(self, definition: WatcherDefinition) -> str:
        """Create a new watcher and return its ID."""
        watcher = Watcher(
            name=definition.name,
            condition=definition.condition,
            check_fn=definition.check_fn,
            interval_seconds=definition.interval_seconds or self._default_interval,
            action_on_trigger=definition.action_on_trigger,
            mode=definition.mode,
            expires_at=definition.expires_at,
        )
        self._watchers[watcher.id] = watcher
        await self._save_watcher(watcher)
        logger.info("watcher_created", watcher_id=watcher.id, name=watcher.name)
        return watcher.id

    async def list_watchers(self, status: str | None = None) -> list[Watcher]:
        """List watchers, optionally filtered by status."""
        if status:
            return [w for w in self._watchers.values() if w.status == status]
        return list(self._watchers.values())

    async def get_watcher(self, watcher_id: str) -> Watcher | None:
        """Get a watcher by ID (returns None if not found)."""
        return self._watchers.get(watcher_id)

    async def pause_watcher(self, watcher_id: str) -> None:
        """Pause an active watcher."""
        w = self._watchers.get(watcher_id)
        if w is None:
            raise ValueError(f"Watcher not found: {watcher_id}")
        if w.status == "active":
            w.status = "paused"
            await self._save_watcher(w)
            logger.info("watcher_paused", watcher_id=watcher_id)

    async def resume_watcher(self, watcher_id: str) -> None:
        """Resume a paused watcher."""
        w = self._watchers.get(watcher_id)
        if w is None:
            raise ValueError(f"Watcher not found: {watcher_id}")
        if w.status == "paused":
            w.status = "active"
            w.consecutive_failures = 0
            await self._save_watcher(w)
            logger.info("watcher_resumed", watcher_id=watcher_id)

    async def cancel_watcher(self, watcher_id: str) -> None:
        """Cancel a watcher (terminal state)."""
        w = self._watchers.get(watcher_id)
        if w is None:
            raise ValueError(f"Watcher not found: {watcher_id}")
        w.status = "cancelled"
        await self._save_watcher(w)
        logger.info("watcher_cancelled", watcher_id=watcher_id)

    # -- Prompt context -------------------------------------------------------

    def build_watchers_summary(self) -> str:
        """Build a text summary of active watchers for the agent prompt."""
        active = [w for w in self._watchers.values() if w.status == "active"]
        if not active:
            return ""
        lines: list[str] = []
        for w in active:
            fired = f", fired {w.fire_count}x" if w.fire_count else ""
            lines.append(
                f"- [{w.id[:8]}] \"{w.name}\": {w.condition} "
                f"(every {w.interval_seconds}s, {w.mode}{fired})"
            )
        return "\n".join(lines)

    # -- Check loop -----------------------------------------------------------

    async def _check_loop(self) -> None:
        """Main polling loop — checks watchers at their configured intervals."""
        while self._running:
            try:
                now = _utcnow()
                for watcher in list(self._watchers.values()):
                    if not self._running:
                        break
                    if watcher.status != "active":
                        continue
                    # Check expiry
                    if watcher.expires_at and watcher.expires_at <= now:
                        watcher.status = "expired"
                        await self._save_watcher(watcher)
                        continue
                    # Check if it's time
                    if watcher.last_checked:
                        next_check = watcher.last_checked + timedelta(
                            seconds=watcher.interval_seconds,
                        )
                        if next_check > now:
                            continue
                    await self._check_watcher(watcher)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("watcher_loop_error", exc_info=True)

            await asyncio.sleep(1)

    async def _check_watcher(self, watcher: Watcher) -> None:
        """Execute a single watcher check."""
        now = _utcnow()
        try:
            # 1. Call the tool
            result = await self._tools.execute_tool(
                watcher.check_fn.tool,
                watcher.check_fn.tool_params,
            )
            if not result.success:
                raise RuntimeError(result.error or "Tool call failed")

            # 2. Extract numeric value
            current_value = extract_value(
                result.result, watcher.check_fn.result_field,
            )

            # 3. Resolve threshold (may involve dynamic variable tool calls)
            threshold = await self._resolve_threshold(watcher.check_fn)

            # 4. Compare
            op_fn = _OPERATORS.get(watcher.check_fn.operator)
            if op_fn is None:
                raise ValueError(f"Unknown operator: {watcher.check_fn.operator}")
            triggered = op_fn(current_value, threshold)

            # 5. Update watcher state
            watcher.consecutive_failures = 0
            watcher.last_checked = now

            if triggered:
                watcher.fire_count += 1
                if watcher.mode == "one_shot":
                    watcher.status = "triggered"

                alert = WatcherAlert(
                    source="watcher_manager",
                    watcher_id=watcher.id,
                    watcher_name=watcher.name,
                    condition=watcher.condition,
                    current_value=current_value,
                    threshold_value=threshold,
                    priority=Priority.high,
                )
                await self._bus.publish(alert)
                logger.info(
                    "watcher_fired",
                    watcher_id=watcher.id,
                    name=watcher.name,
                    value=current_value,
                    threshold=threshold,
                )

            await self._save_watcher(watcher)

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            watcher.consecutive_failures += 1
            watcher.last_checked = now
            logger.warning(
                "watcher_check_failed",
                watcher_id=watcher.id,
                name=watcher.name,
                failures=watcher.consecutive_failures,
                error=str(exc),
            )
            if watcher.consecutive_failures >= self._max_failures:
                watcher.status = "paused"
                await self._bus.publish(Notification(
                    source="watcher_manager",
                    urgency="high",
                    title=f"Watcher paused: {watcher.name}",
                    body=(
                        f"Watcher '{watcher.name}' was paused after "
                        f"{self._max_failures} consecutive check failures. "
                        f"Last error: {exc}"
                    ),
                ))
            await self._save_watcher(watcher)

    async def _resolve_threshold(self, check: CheckDefinition) -> float:
        """Resolve the threshold expression, calling tools for dynamic variables."""
        variables: dict[str, float] = {}
        for var_name, source in check.variables.items():
            result = await self._tools.execute_tool(source.tool, source.tool_params)
            if not result.success:
                raise RuntimeError(
                    f"Failed to resolve variable '{var_name}': {result.error}"
                )
            variables[var_name] = extract_value(result.result, source.result_field)

        return safe_eval(check.threshold, variables)

    # -- Persistence ----------------------------------------------------------

    async def _save_watcher(self, watcher: Watcher) -> None:
        """Persist a watcher to the state store."""
        try:
            await self._state.kv_set(
                _KV_NAMESPACE, watcher.id, watcher.model_dump(mode="json"),
            )
        except Exception:
            logger.warning("watcher_save_failed", watcher_id=watcher.id, exc_info=True)

    async def _load(self) -> None:
        """Load all persisted watchers from the state store."""
        try:
            raw = await self._state.kv_list(_KV_NAMESPACE)
        except Exception:
            logger.warning("watcher_load_failed", exc_info=True)
            return

        for watcher_id, data in raw.items():
            try:
                self._watchers[watcher_id] = Watcher.model_validate(data)
            except Exception:
                logger.warning(
                    "watcher_load_invalid", watcher_id=watcher_id, exc_info=True,
                )
