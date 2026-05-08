"""Notification engine — routes alerts to users by urgency.

Subscribes to notification-worthy events on the bus and delivers them
to the user via ``Notification`` events.  Critical/high notifications
are delivered immediately; low-priority ones are batched into periodic
digests.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

import structlog

from evion.core.bus import EventBus
from evion.core.events import Event, Notification, Priority, WatcherAlert

__all__ = ["NotificationEngine"]

logger = structlog.get_logger("evion.watchers.notifications")


class NotificationEngine:
    """Routes notification-worthy events to the user by urgency.

    Urgency routing:
      - ``critical`` / ``high``  → delivered immediately
      - ``normal``               → delivered immediately (next convenient moment)
      - ``low``                  → batched into periodic digests

    Features:
      - Deduplication with configurable cooldown
      - Digest batching for low-priority notifications
    """

    def __init__(
        self,
        *,
        bus: EventBus,
        digest_interval: int = 900,
        dedup_cooldown: int = 300,
    ) -> None:
        self._bus = bus
        self._digest_interval = digest_interval
        self._dedup_cooldown = dedup_cooldown

        self._sub_ids: list[str] = []
        self._digest_buffer: list[Notification] = []
        self._recent: dict[str, datetime] = {}
        self._digest_task: asyncio.Task | None = None
        self._running = False

    @property
    def digest_buffer(self) -> list[Notification]:
        """Read-only view of the pending digest buffer."""
        return list(self._digest_buffer)

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Subscribe to notification-worthy events and start digest loop."""
        self._sub_ids.append(
            self._bus.subscribe(
                self._on_watcher_alert,
                event_types=["watcher_alert"],
            )
        )
        self._running = True
        if self._digest_interval > 0:
            self._digest_task = asyncio.create_task(self._digest_loop())
        logger.info("notification_engine_started")

    async def stop(self) -> None:
        """Unsubscribe and flush remaining digest."""
        self._running = False
        for sid in self._sub_ids:
            self._bus.unsubscribe(sid)
        self._sub_ids.clear()

        if self._digest_task is not None:
            self._digest_task.cancel()
            try:
                await self._digest_task
            except asyncio.CancelledError:
                pass
            self._digest_task = None

        # Flush remaining low-priority items
        if self._digest_buffer:
            await self._flush_digest()
        logger.info("notification_engine_stopped")

    # -- Event handlers -------------------------------------------------------

    async def _on_watcher_alert(self, event: Event) -> None:
        """Handle a WatcherAlert — route based on urgency."""
        if not isinstance(event, WatcherAlert):
            return

        # Determine urgency from event priority
        urgency = event.priority.value if isinstance(event.priority, Priority) else "normal"

        # Deduplication check
        dedup_key = f"watcher:{event.watcher_id}"
        if self._is_duplicate(dedup_key):
            logger.debug("notification_deduped", key=dedup_key)
            return
        self._record_sent(dedup_key)

        # Format the notification
        title = f"Alert: {event.watcher_name}"
        body = event.condition
        if event.current_value is not None:
            body += f"\nCurrent value: {event.current_value}"
        if event.threshold_value is not None:
            body += f"\nThreshold: {event.threshold_value}"

        notification = Notification(
            source="notification_engine",
            urgency=urgency,
            title=title,
            body=body,
        )

        if urgency in ("critical", "high", "normal"):
            await self._bus.publish(notification)
        else:
            self._digest_buffer.append(notification)

    # -- Digest ---------------------------------------------------------------

    async def _digest_loop(self) -> None:
        """Periodically flush the low-priority digest buffer."""
        while self._running:
            try:
                await asyncio.sleep(self._digest_interval)
            except asyncio.CancelledError:
                raise
            if self._digest_buffer:
                await self._flush_digest()

    async def _flush_digest(self) -> None:
        """Publish a single digest notification from buffered items."""
        if not self._digest_buffer:
            return

        items = self._digest_buffer[:]
        self._digest_buffer.clear()

        lines = [f"- {n.title}: {n.body}" for n in items[:20]]
        body = "\n".join(lines)

        await self._bus.publish(Notification(
            source="notification_engine",
            urgency="low",
            title=f"Notification Digest ({len(items)} items)",
            body=body,
        ))
        logger.info("notification_digest_flushed", count=len(items))

    # -- Deduplication --------------------------------------------------------

    def _is_duplicate(self, key: str) -> bool:
        """Check if a notification key was sent within the cooldown period."""
        last = self._recent.get(key)
        if last is None:
            return False
        elapsed = (datetime.now(timezone.utc) - last).total_seconds()
        return elapsed < self._dedup_cooldown

    def _record_sent(self, key: str) -> None:
        """Record a notification as sent for dedup tracking."""
        self._recent[key] = datetime.now(timezone.utc)
        # Prune old entries to prevent unbounded growth
        if len(self._recent) > 500:
            cutoff = datetime.now(timezone.utc)
            self._recent = {
                k: v for k, v in self._recent.items()
                if (cutoff - v).total_seconds() < self._dedup_cooldown
            }
