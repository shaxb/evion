"""Async event bus — the central nervous system of Evion.

Every component communicates through the bus via publish/subscribe.
Each subscriber gets its own ``asyncio.Queue`` so slow handlers never
block fast ones.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

import structlog

from evion.core.events import Event

__all__ = ["EventBus", "BusMetrics"]

logger = structlog.get_logger("evion.core.bus")

# Type alias for async handler functions
HandlerFn = Callable[[Event], Coroutine[Any, Any, None]]
FilterFn = Callable[[Event], bool]


# ---------------------------------------------------------------------------
# Subscription bookkeeping
# ---------------------------------------------------------------------------

@dataclass
class _Subscription:
    """Internal record for a single subscriber."""

    id: str
    handler: HandlerFn
    event_types: list[str] | None
    filter_fn: FilterFn | None
    queue: asyncio.Queue[Event | None]
    task: asyncio.Task | None = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@dataclass
class BusMetrics:
    """Simple counters for bus activity — useful for debugging."""

    events_published: int = 0
    events_dispatched: int = 0
    handler_errors: int = 0
    events_dropped: int = 0


# ---------------------------------------------------------------------------
# EventBus
# ---------------------------------------------------------------------------

class EventBus:
    """Async pub/sub event bus.

    Usage::

        bus = EventBus()
        await bus.start()

        sub_id = bus.subscribe(my_handler, event_types=["incoming_message"])
        await bus.publish(IncomingMessage(...))

        bus.unsubscribe(sub_id)
        await bus.stop()
    """

    def __init__(self, *, history_size: int = 100) -> None:
        self._subscriptions: dict[str, _Subscription] = {}
        self._running = False
        self._metrics = BusMetrics()
        self._history: deque[Event] = deque(maxlen=history_size)

    # -- Properties -----------------------------------------------------------

    @property
    def metrics(self) -> BusMetrics:
        """Return current bus metrics."""
        return self._metrics

    @property
    def history(self) -> list[Event]:
        """Return the last N events (most recent last)."""
        return list(self._history)

    @property
    def running(self) -> bool:
        return self._running

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Start the bus — activate all existing subscriber dispatch loops."""
        if self._running:
            return
        self._running = True
        # Start dispatch tasks for any subscribers that were registered before start()
        for sub in self._subscriptions.values():
            if sub.task is None or sub.task.done():
                sub.task = asyncio.create_task(
                    self._dispatch_loop(sub), name=f"bus-dispatch-{sub.id[:8]}"
                )
        logger.info("event_bus_started", subscribers=len(self._subscriptions))

    async def stop(self) -> None:
        """Stop the bus — drain queues and cancel dispatch tasks."""
        if not self._running:
            return
        self._running = False

        # Send sentinel (None) to each subscriber queue to unblock the loop
        for sub in self._subscriptions.values():
            try:
                sub.queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

        # Wait for all dispatch tasks to finish
        tasks = [
            sub.task for sub in self._subscriptions.values()
            if sub.task is not None and not sub.task.done()
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        logger.info(
            "event_bus_stopped",
            published=self._metrics.events_published,
            dispatched=self._metrics.events_dispatched,
            errors=self._metrics.handler_errors,
        )

    # -- Pub/Sub --------------------------------------------------------------

    async def publish(self, event: Event) -> None:
        """Publish an event to all matching subscribers.

        Events are also stored in the in-memory history ring buffer.

        Note: This method is async for forward-compatibility (e.g.,
        persistence middleware, backpressure) even though the current
        implementation only uses synchronous queue operations.
        """
        self._metrics.events_published += 1
        self._history.append(event)

        for sub in list(self._subscriptions.values()):
            if not self._matches(sub, event):
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                self._metrics.events_dropped += 1
                logger.warning(
                    "subscriber_queue_full",
                    subscription_id=sub.id,
                    event_type=event.event_type,
                )

    def subscribe(
        self,
        handler: HandlerFn,
        *,
        event_types: list[str] | None = None,
        filter_fn: FilterFn | None = None,
    ) -> str:
        """Register a handler to receive events.

        Args:
            handler: Async callable ``(event) -> None``.
            event_types: If given, only events with matching ``event_type``
                         are delivered.
            filter_fn: If given, only events for which ``filter_fn(event)``
                       returns ``True`` are delivered.

        Returns:
            A subscription ID (UUID) that can be passed to ``unsubscribe()``.
        """
        sub_id = str(uuid.uuid4())
        sub = _Subscription(
            id=sub_id,
            handler=handler,
            event_types=event_types,
            filter_fn=filter_fn,
            queue=asyncio.Queue(maxsize=1000),
        )

        # If the bus is already running, start the dispatch loop immediately
        if self._running:
            sub.task = asyncio.create_task(
                self._dispatch_loop(sub), name=f"bus-dispatch-{sub_id[:8]}"
            )

        self._subscriptions[sub_id] = sub
        logger.debug(
            "subscriber_added",
            subscription_id=sub_id,
            event_types=event_types,
        )
        return sub_id

    def unsubscribe(self, subscription_id: str) -> None:
        """Remove a subscriber by ID."""
        sub = self._subscriptions.pop(subscription_id, None)
        if sub is None:
            logger.warning("unsubscribe_unknown_id", subscription_id=subscription_id)
            return

        # Cancel the dispatch task
        if sub.task is not None and not sub.task.done():
            sub.task.cancel()

        logger.debug("subscriber_removed", subscription_id=subscription_id)

    # -- Convenience ----------------------------------------------------------

    async def wait_for(
        self,
        event_type: str,
        *,
        timeout: float | None = None,
        filter_fn: FilterFn | None = None,
    ) -> Event:
        """Wait for a single event of the given type and return it.

        Subscribes temporarily, waits for the first matching event, then
        unsubscribes. Raises ``asyncio.TimeoutError`` if *timeout* is
        exceeded.
        """
        future: asyncio.Future[Event] = asyncio.get_running_loop().create_future()

        async def _one_shot(event: Event) -> None:
            if not future.done():
                future.set_result(event)

        sub_id = self.subscribe(
            _one_shot, event_types=[event_type], filter_fn=filter_fn
        )

        try:
            return await asyncio.wait_for(future, timeout=timeout)
        finally:
            self.unsubscribe(sub_id)

    # -- Internal -------------------------------------------------------------

    @staticmethod
    def _matches(sub: _Subscription, event: Event) -> bool:
        """Check if an event matches a subscription's filters."""
        if sub.event_types is not None and event.event_type not in sub.event_types:
            return False
        if sub.filter_fn is not None:
            try:
                if not sub.filter_fn(event):
                    return False
            except Exception:
                # Defensive: a broken filter should not crash the bus
                return False
        return True

    async def _dispatch_loop(self, sub: _Subscription) -> None:
        """Per-subscriber dispatch loop — reads from the queue and calls handler."""
        while True:
            try:
                event = await sub.queue.get()
            except asyncio.CancelledError:
                break

            # None is our sentinel for "stop"
            if event is None:
                break

            try:
                await sub.handler(event)
                self._metrics.events_dispatched += 1
            except Exception:
                self._metrics.handler_errors += 1
                logger.exception(
                    "handler_error",
                    subscription_id=sub.id,
                    handler=getattr(sub.handler, "__qualname__", repr(sub.handler)),
                    event_type=event.event_type,
                )
