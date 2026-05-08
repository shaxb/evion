"""Episodic memory — stores raw events as they happen.

Captures conversations, messages, tool results, and decisions flowing
through the event bus.  Every stored record gets lightweight entity
extraction (regex-based for v1) so "what did mom say?" can be answered
without a full-text scan.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

import structlog

from evion.core.state import MemoryRecord, SearchResult, StateStore

__all__ = [
    "EpisodicMemory",
    "extract_entities",
]

logger = structlog.get_logger("evion.memory.episodic")

# ---------------------------------------------------------------------------
# Entity extraction (regex-based v1)
# ---------------------------------------------------------------------------

# Matches times like "2:30 PM", "14:00", "10 AM"
_TIME_RE = re.compile(
    r"\b(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)?)\b"
    r"|\b(\d{1,2}\s*(?:AM|PM|am|pm))\b",
)

# Matches dates like "2024-01-15", "Jan 15", "January 15, 2024", "15/01/2024"
_DATE_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2})\b"
    r"|\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+\d{1,2}(?:,?\s+\d{4})?)\b"
    r"|\b(\d{1,2}/\d{1,2}/\d{2,4})\b",
    re.IGNORECASE,
)

# Matches relative time references
_RELATIVE_TIME_RE = re.compile(
    r"\b(today|tomorrow|yesterday|next\s+(?:week|month|year)"
    r"|last\s+(?:week|month|year)|this\s+(?:morning|afternoon|evening))\b",
    re.IGNORECASE,
)

# Matches monetary amounts like "$100", "100 USD", "€50.99", "50%"
_AMOUNT_RE = re.compile(
    r"(?:[$€£¥]\s?\d[\d,]*(?:\.\d{1,2})?)"
    r"|\b(\d[\d,]*(?:\.\d{1,2})?\s*(?:USD|EUR|GBP|BTC|ETH|USDT|%|percent))(?=[\s,;.!?]|$)",
    re.IGNORECASE,
)

# Matches URLs
_URL_RE = re.compile(
    r"https?://[^\s<>\"']+",
    re.IGNORECASE,
)

# Matches email addresses
_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Z|a-z]{2,}\b",
)


def extract_entities(text: str) -> dict[str, list[str]]:
    """Extract entities from text using regex patterns.

    Returns a dict with entity categories as keys and lists of matched
    strings as values.  Categories: ``times``, ``dates``, ``amounts``,
    ``urls``, ``emails``, ``relative_times``.

    Empty categories are omitted from the result.
    """
    entities: dict[str, list[str]] = {}

    # Times
    times = [
        m.group(0).strip()
        for m in _TIME_RE.finditer(text)
    ]
    if times:
        entities["times"] = _dedupe(times)

    # Dates
    dates = [
        m.group(0).strip()
        for m in _DATE_RE.finditer(text)
    ]
    if dates:
        entities["dates"] = _dedupe(dates)

    # Relative time references
    rel = [
        m.group(0).strip().lower()
        for m in _RELATIVE_TIME_RE.finditer(text)
    ]
    if rel:
        entities["relative_times"] = _dedupe(rel)

    # Amounts
    amounts = [
        m.group(0).strip()
        for m in _AMOUNT_RE.finditer(text)
    ]
    if amounts:
        entities["amounts"] = _dedupe(amounts)

    # URLs
    urls = [m.group(0) for m in _URL_RE.finditer(text)]
    if urls:
        entities["urls"] = _dedupe(urls)

    # Emails
    emails = [m.group(0) for m in _EMAIL_RE.finditer(text)]
    if emails:
        entities["emails"] = _dedupe(emails)

    return entities


def _dedupe(items: list[str]) -> list[str]:
    """Remove duplicates while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


# ---------------------------------------------------------------------------
# EpisodicMemory
# ---------------------------------------------------------------------------

class EpisodicMemory:
    """Episodic memory layer — stores and recalls raw events.

    Wraps :class:`StateStore` for the ``episodic`` memory layer, adding
    automatic entity extraction on ingest and FTS5-backed recall.

    Usage::

        epi = EpisodicMemory(state_store)
        await epi.capture("user said hello at 2:30 PM", source="cli")
        results = await epi.recall("hello")
    """

    LAYER = "episodic"

    def __init__(self, state_store: StateStore) -> None:
        self._store = state_store

    # -- Write ----------------------------------------------------------------

    async def capture(
        self,
        content: str,
        *,
        source: str = "system",
        tags: list[str] | None = None,
        extra_entities: dict[str, Any] | None = None,
        expires_at: datetime | None = None,
    ) -> MemoryRecord:
        """Store an episodic event with automatic entity extraction.

        Args:
            content: The raw text to store.
            source: Origin channel/component (e.g. ``"cli"``, ``"telegram"``).
            tags: Optional classification tags.
            extra_entities: Extra entities to merge with auto-extracted ones.
            expires_at: Optional expiration timestamp.

        Returns:
            The stored :class:`MemoryRecord`.
        """
        entities = extract_entities(content)
        if extra_entities:
            for key, val in extra_entities.items():
                if key in entities and isinstance(entities[key], list):
                    if isinstance(val, list):
                        entities[key] = _dedupe(entities[key] + val)
                    else:
                        entities[key].append(val)
                else:
                    entities[key] = val

        record = MemoryRecord(
            layer=self.LAYER,
            source=source,
            content=content,
            entities=entities,
            tags=tags or [],
            expires_at=expires_at,
        )

        await self._store.store_memory(record)

        logger.debug(
            "episodic_captured",
            record_id=record.id,
            source=source,
            entities_count=sum(
                len(v) if isinstance(v, list) else 1
                for v in entities.values()
            ),
        )

        return record

    # -- Read -----------------------------------------------------------------

    async def recall(
        self,
        query: str,
        *,
        since: datetime | None = None,
        source: str | None = None,
        entities: dict[str, Any] | None = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        """Recall episodic memories matching a natural-language query.

        Uses FTS5 full-text search first, then falls back to SQL filtering
        if FTS is disabled.

        Args:
            query: Natural language or keyword query.
            since: Only return memories after this timestamp.
            source: Filter by source channel.
            entities: Filter by entity key-value pairs.
            limit: Maximum results to return.

        Returns:
            List of matching :class:`MemoryRecord` objects, newest first.
        """
        # Try FTS5 first — fast path
        fts_results = await self._store.search(
            query, tables=["memory"], limit=limit * 2,
        )

        # Filter FTS results to episodic layer only
        episodic_ids: set[str] = set()
        for result in fts_results:
            record = result.record
            if record.get("layer") == self.LAYER:
                episodic_ids.add(result.record_id)

        # If FTS returned results, fetch full records by ID
        if episodic_ids:
            records = await self._store.query_memory(
                layer=self.LAYER,
                source=source,
                since=since,
                entities=entities,
                limit=limit * 3,  # Over-fetch to account for ID filter
            )
            # Keep only records matching FTS hit IDs, preserving FTS rank order
            id_to_record = {r.id: r for r in records if r.id in episodic_ids}
            # Preserve FTS rank order
            ordered = []
            for result in fts_results:
                if result.record_id in id_to_record:
                    ordered.append(id_to_record[result.record_id])
            return ordered[:limit]

        # Fallback to plain SQL query (no FTS or no matches)
        return await self._store.query_memory(
            layer=self.LAYER,
            source=source,
            since=since,
            entities=entities,
            limit=limit,
        )

    async def count(self) -> int:
        """Return the total number of episodic memories."""
        return await self._store.count_memory(self.LAYER)
