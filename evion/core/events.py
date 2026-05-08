"""Typed event definitions for the Evion event bus.

All inter-component communication goes through events published on the bus.
Every event extends the ``Event`` base model (Pydantic) with a discriminator
``event_type`` field.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "Priority",
    "Event",
    "IncomingMessage",
    "OutgoingMessage",
    "Command",
    "Notification",
    "ToolResult",
    "ConnectorEvent",
    "SystemEvent",
    "WatcherAlert",
    "ApprovalRequest",
    "ApprovalResponse",
]


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------

class Priority(str, Enum):
    """Event priority levels."""

    critical = "critical"
    high = "high"
    normal = "normal"
    low = "low"


# ---------------------------------------------------------------------------
# Base event
# ---------------------------------------------------------------------------

def _new_id() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Event(BaseModel):
    """Base event — all events on the bus extend this.

    Events are frozen (immutable) after construction to prevent accidental
    mutation and to guarantee that ``event_type`` discriminators set by
    subclasses cannot be overwritten at runtime.

    Fields:
        id: Unique event identifier (UUID).
        event_type: Discriminator string — set automatically by subclasses.
        source: Which component emitted the event.
        timestamp: When the event was created (UTC).
        payload: Flexible data dict.
        priority: Criticality level.
        metadata: Optional extra context.
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=_new_id, description="Unique event ID")
    event_type: str = Field(default="event", description="Event type discriminator")
    source: str = Field(default="system", description="Emitting component")
    timestamp: datetime = Field(default_factory=_utcnow, description="Creation time (UTC)")
    payload: dict[str, Any] = Field(default_factory=dict, description="Flexible data")
    priority: Priority = Field(default=Priority.normal, description="Event priority")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Optional context")


# ---------------------------------------------------------------------------
# Specific event types
# ---------------------------------------------------------------------------

class IncomingMessage(Event):
    """Message received from an external channel (chat, email, etc.)."""

    event_type: str = Field(default="incoming_message", init=False)
    channel: str = Field(description="Source channel (telegram, email, cli, …)")
    sender: str = Field(description="Who sent the message")
    content: str = Field(description="Message content")
    thread_id: str = Field(default="", description="Conversation/thread ID")


class OutgoingMessage(Event):
    """Agent sends a message to an external channel."""

    event_type: str = Field(default="outgoing_message", init=False)
    channel: str = Field(description="Target channel")
    recipient: str = Field(description="Who to send to")
    content: str = Field(description="Message content")


class Command(Event):
    """User issues a direct command."""

    event_type: str = Field(default="command", init=False)
    raw_input: str = Field(description="Raw user input")
    parsed_intent: str = Field(default="", description="Parsed intent (if available)")


class Notification(Event):
    """Agent proactively notifies the user."""

    event_type: str = Field(default="notification", init=False)
    urgency: str = Field(default="normal", description="Notification urgency")
    title: str = Field(description="Short title")
    body: str = Field(description="Notification body")


class ToolResult(Event):
    """Result from a tool invocation."""

    event_type: str = Field(default="tool_result", init=False)
    tool_name: str = Field(description="Name of the tool called")
    success: bool = Field(description="Whether the call succeeded")
    result: Any = Field(default=None, description="Tool output")
    error: str | None = Field(default=None, description="Error message if failed")


class ConnectorEvent(Event):
    """Raw event pushed by a connector."""

    event_type: str = Field(default="connector_event", init=False)
    connector_name: str = Field(description="Which connector emitted this")
    event_data: dict[str, Any] = Field(default_factory=dict, description="Raw data")


class SystemEvent(Event):
    """Internal system events (startup, shutdown, errors, etc.)."""

    event_type: str = Field(default="system_event", init=False)
    system_type: str = Field(description="Sub-type: startup, shutdown, error, …")
    details: str = Field(default="", description="Human-readable details")


class WatcherAlert(Event):
    """A watcher condition was met."""

    event_type: str = Field(default="watcher_alert", init=False)
    watcher_id: str = Field(description="ID of the watcher that triggered")
    watcher_name: str = Field(default="", description="Human-readable watcher name")
    condition: str = Field(description="Description of the condition")
    current_value: Any = Field(default=None, description="The value that triggered the alert")
    threshold_value: Any = Field(default=None, description="The threshold that was exceeded")


class ApprovalRequest(Event):
    """Autonomy gate requesting user approval for an action."""

    event_type: str = Field(default="approval_request", init=False)
    request_id: str = Field(description="Unique approval request ID")
    tool_name: str = Field(description="Tool the agent wants to use")
    params_summary: str = Field(default="", description="Summary of tool parameters")
    risk_level: str = Field(description="Risk level of the action")
    category: str = Field(description="Action category")
    reason: str = Field(default="", description="Why approval is needed")


class ApprovalResponse(Event):
    """User's response to an autonomy gate approval request."""

    event_type: str = Field(default="approval_response", init=False)
    request_id: str = Field(description="ID of the original approval request")
    approved: bool = Field(description="Whether the user approved the action")
    responder: str = Field(default="cli", description="Which interface responded")
