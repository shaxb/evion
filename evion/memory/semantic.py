"""Semantic memory — distilled facts and relationships.

Stores structured knowledge extracted from episodic memories: user
preferences, relationships, routines, and general facts.  Each fact
carries a confidence score that increases on confirmation and
decreases on contradiction.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.core.state import MemoryRecord, StateStore

__all__ = [
    "SemanticMemory",
    "SemanticRecord",
]

logger = structlog.get_logger("evion.memory.semantic")

# Valid categories for semantic facts
CATEGORIES = frozenset({
    "person",
    "preference",
    "routine",
    "fact",
    "relationship",
})


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SemanticRecord(BaseModel):
    """A distilled semantic fact with confidence tracking.

    Stored inside :class:`MemoryRecord.content` as JSON so we can
    leverage existing FTS5 and SQL infrastructure.
    """

    fact: str = Field(description="Human-readable fact statement")
    confidence: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Confidence score (0–1).  Increases on confirmation.",
    )
    category: str = Field(
        default="fact",
        description="Category: person, preference, routine, fact, relationship",
    )
    source_events: list[str] = Field(
        default_factory=list,
        description="IDs of episodic events that contributed to this fact",
    )
    first_seen: datetime = Field(default_factory=_utcnow)
    last_confirmed: datetime = Field(default_factory=_utcnow)
    deprecated: bool = Field(
        default=False,
        description="True when a newer contradicting fact replaces this one",
    )


# ---------------------------------------------------------------------------
# SemanticMemory
# ---------------------------------------------------------------------------

class SemanticMemory:
    """Semantic memory layer — stores and queries distilled facts.

    Facts are stored as :class:`MemoryRecord` with ``layer="semantic"``
    and the structured :class:`SemanticRecord` serialised inside
    ``MemoryRecord.content``.

    Usage::

        sem = SemanticMemory(state_store)
        await sem.store_fact("Mom's name is Fatima", category="person")
        results = await sem.lookup("mom")
    """

    LAYER = "semantic"

    def __init__(self, state_store: StateStore) -> None:
        self._store = state_store

    # -- Write ----------------------------------------------------------------

    async def store_fact(
        self,
        fact: str,
        *,
        category: str = "fact",
        confidence: float = 0.5,
        source_event_ids: list[str] | None = None,
        tags: list[str] | None = None,
    ) -> MemoryRecord:
        """Store a new semantic fact.

        If a semantically identical fact already exists (same ``fact``
        text, case-insensitive), its confidence is **confirmed** instead
        of creating a duplicate.

        Args:
            fact: The fact statement.
            category: Classification (must be in :data:`CATEGORIES`).
            confidence: Initial confidence (0–1).
            source_event_ids: Episodic event IDs this fact was derived from.
            tags: Optional classification tags.

        Returns:
            The stored (or updated) :class:`MemoryRecord`.
        """
        if category not in CATEGORIES:
            logger.warning("invalid_category", category=category, using="fact")
            category = "fact"

        # Check for existing duplicate (exact match on fact text)
        existing = await self._find_exact(fact)
        if existing is not None:
            return await self._confirm_fact(existing, source_event_ids)

        sem = SemanticRecord(
            fact=fact,
            confidence=confidence,
            category=category,
            source_events=source_event_ids or [],
        )

        record = MemoryRecord(
            layer=self.LAYER,
            source="semantic",
            content=sem.model_dump_json(),
            entities={"category": category},
            tags=tags or [category],
        )

        await self._store.store_memory(record)

        logger.debug(
            "semantic_stored",
            record_id=record.id,
            fact=fact[:100],
            category=category,
            confidence=confidence,
        )
        return record

    async def deprecate_fact(
        self,
        record_id: str,
        replacement_fact: str | None = None,
    ) -> None:
        """Mark a fact as deprecated (superseded by a new one).

        If ``replacement_fact`` is given, a new fact is stored automatically.

        Args:
            record_id: ID of the :class:`MemoryRecord` to deprecate.
            replacement_fact: Optional replacement fact text.
        """
        records = await self._store.query_memory(layer=self.LAYER, limit=500)
        for rec in records:
            if rec.id == record_id:
                sem = self._parse_content(rec)
                if sem is not None:
                    sem.deprecated = True
                    rec_updated = MemoryRecord(
                        id=rec.id,
                        layer=self.LAYER,
                        source=rec.source,
                        content=sem.model_dump_json(),
                        entities=rec.entities,
                        tags=rec.tags,
                        timestamp=rec.timestamp,
                        expires_at=rec.expires_at,
                    )
                    await self._store.update_memory(rec_updated)
                    logger.info("semantic_deprecated", record_id=record_id)
                break

        if replacement_fact:
            await self.store_fact(replacement_fact)

    # -- Read -----------------------------------------------------------------

    async def lookup(
        self,
        query: str,
        *,
        category: str | None = None,
        include_deprecated: bool = False,
        limit: int = 20,
    ) -> list[SemanticRecord]:
        """Look up semantic facts matching a query.

        Uses FTS5 to search fact text, then filters by category and
        deprecated status.

        Args:
            query: Natural language or keyword query.
            category: Filter by fact category.
            include_deprecated: Include deprecated facts.
            limit: Maximum results.

        Returns:
            List of matching :class:`SemanticRecord` objects.
        """
        # FTS5 search on memory table, then filter to semantic layer
        fts_results = await self._store.search(
            query, tables=["memory"], limit=limit * 3,
        )

        # Collect semantic record IDs from FTS hits
        semantic_ids: set[str] = set()
        for result in fts_results:
            if result.record.get("layer") == self.LAYER:
                semantic_ids.add(result.record_id)

        # Fetch full records
        if semantic_ids:
            records = await self._store.query_memory(
                layer=self.LAYER, limit=limit * 3,
            )
            records = [r for r in records if r.id in semantic_ids]
        else:
            # Fallback: fetch all semantic and filter in Python
            records = await self._store.query_memory(
                layer=self.LAYER, limit=limit * 3,
            )

        results: list[SemanticRecord] = []
        query_lower = query.lower()

        for rec in records:
            sem = self._parse_content(rec)
            if sem is None:
                continue
            if sem.deprecated and not include_deprecated:
                continue
            if category and sem.category != category:
                continue

            # If no FTS hits, do a simple keyword match
            if not semantic_ids:
                if query_lower not in sem.fact.lower():
                    continue

            results.append(sem)

        # Sort by confidence descending, then most recently confirmed first
        results.sort(key=lambda s: (-s.confidence, -s.last_confirmed.timestamp()))
        return results[:limit]

    async def get_all_facts(
        self,
        *,
        category: str | None = None,
        include_deprecated: bool = False,
    ) -> list[SemanticRecord]:
        """Return all semantic facts, optionally filtered.

        Args:
            category: Filter by category.
            include_deprecated: Include deprecated facts.

        Returns:
            List of :class:`SemanticRecord` objects.
        """
        records = await self._store.query_memory(layer=self.LAYER, limit=1000)

        results: list[SemanticRecord] = []
        for rec in records:
            sem = self._parse_content(rec)
            if sem is None:
                continue
            if sem.deprecated and not include_deprecated:
                continue
            if category and sem.category != category:
                continue
            results.append(sem)

        return results

    # -- Helpers --------------------------------------------------------------

    async def _find_exact(self, fact: str) -> MemoryRecord | None:
        """Find an existing fact with the same text (case-insensitive)."""
        records = await self._store.query_memory(layer=self.LAYER, limit=500)
        fact_lower = fact.lower()

        for rec in records:
            sem = self._parse_content(rec)
            if sem is not None and sem.fact.lower() == fact_lower:
                return rec
        return None

    async def _confirm_fact(
        self,
        record: MemoryRecord,
        source_event_ids: list[str] | None = None,
    ) -> MemoryRecord:
        """Increase confidence of an existing fact (confirmation)."""
        sem = self._parse_content(record)
        if sem is None:
            return record

        # Boost confidence (max 1.0)
        sem.confidence = min(1.0, sem.confidence + 0.1)
        sem.last_confirmed = datetime.now(timezone.utc)
        if source_event_ids:
            sem.source_events.extend(source_event_ids)

        updated = MemoryRecord(
            id=record.id,
            layer=self.LAYER,
            source=record.source,
            content=sem.model_dump_json(),
            entities=record.entities,
            tags=record.tags,
            timestamp=record.timestamp,
            expires_at=record.expires_at,
        )
        await self._store.update_memory(updated)

        logger.debug(
            "semantic_confirmed",
            record_id=record.id,
            new_confidence=sem.confidence,
        )
        return updated

    @staticmethod
    def _parse_content(record: MemoryRecord) -> SemanticRecord | None:
        """Safely parse a MemoryRecord's content as a SemanticRecord."""
        try:
            return SemanticRecord.model_validate_json(record.content)
        except Exception:
            logger.debug(
                "semantic_parse_failed",
                record_id=record.id,
                content_preview=record.content[:80],
            )
            return None
