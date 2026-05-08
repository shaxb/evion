"""Procedural memory — learned task patterns and workflows.

Stores HOW to do things — successful action sequences the agent has
completed before.  When a similar task appears, the agent can recall
the procedure to speed up reasoning and skip the trial-and-error phase.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.core.state import MemoryRecord, StateStore

__all__ = [
    "ProceduralMemory",
    "Procedure",
]

logger = structlog.get_logger("evion.memory.procedural")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Procedure(BaseModel):
    """A learned task procedure — the agent's "muscle memory".

    Stored inside :class:`MemoryRecord.content` as JSON.
    """

    task_pattern: str = Field(
        description="Description of the task this procedure solves",
    )
    steps: list[str] = Field(
        default_factory=list,
        description="Ordered list of steps to complete the task",
    )
    tools_used: list[str] = Field(
        default_factory=list,
        description="Names of tools invoked during completion",
    )
    success_count: int = Field(
        default=1,
        description="Number of successful executions",
    )
    last_used: datetime = Field(default_factory=_utcnow)
    source_task_ids: list[str] = Field(
        default_factory=list,
        description="IDs of reasoning traces where this procedure was used",
    )
    stale: bool = Field(
        default=False,
        description="True when procedure is potentially outdated",
    )


# ---------------------------------------------------------------------------
# ProceduralMemory
# ---------------------------------------------------------------------------

class ProceduralMemory:
    """Procedural memory layer — stores and recalls task procedures.

    Wraps :class:`StateStore` for the ``procedural`` memory layer,
    storing :class:`Procedure` objects serialised as JSON.

    Usage::

        proc = ProceduralMemory(state_store)
        await proc.store_procedure(
            task_pattern="restart the grid strategy",
            steps=["call trading.get_strategy", "call trading.restart"],
            tools_used=["trading"],
        )
        matches = await proc.find_procedure("restart grid")
    """

    LAYER = "procedural"

    def __init__(self, state_store: StateStore) -> None:
        self._store = state_store

    # -- Write ----------------------------------------------------------------

    async def store_procedure(
        self,
        task_pattern: str,
        *,
        steps: list[str] | None = None,
        tools_used: list[str] | None = None,
        source_task_id: str | None = None,
        tags: list[str] | None = None,
    ) -> MemoryRecord:
        """Store a new procedure or reinforce an existing one.

        If a procedure with the same ``task_pattern`` (case-insensitive)
        already exists, its ``success_count`` is incremented.

        Args:
            task_pattern: Description of the task.
            steps: Ordered action steps.
            tools_used: Tool names involved.
            source_task_id: Reasoning trace ID from this execution.
            tags: Optional classification tags.

        Returns:
            The stored (or updated) :class:`MemoryRecord`.
        """
        # Check for an existing similar procedure
        existing = await self._find_exact(task_pattern)
        if existing is not None:
            return await self._reinforce(existing, source_task_id)

        proc = Procedure(
            task_pattern=task_pattern,
            steps=steps or [],
            tools_used=tools_used or [],
            source_task_ids=[source_task_id] if source_task_id else [],
        )

        record = MemoryRecord(
            layer=self.LAYER,
            source="procedural",
            content=proc.model_dump_json(),
            entities={"tools": tools_used or []},
            tags=tags or [],
        )

        await self._store.store_memory(record)

        logger.debug(
            "procedural_stored",
            record_id=record.id,
            task_pattern=task_pattern[:100],
            steps_count=len(proc.steps),
        )
        return record

    async def mark_stale(self, record_id: str) -> None:
        """Mark a procedure as stale (potentially outdated).

        Args:
            record_id: ID of the :class:`MemoryRecord` to mark stale.
        """
        records = await self._store.query_memory(layer=self.LAYER, limit=500)
        for rec in records:
            if rec.id == record_id:
                proc = self._parse_content(rec)
                if proc is not None:
                    proc.stale = True
                    updated = MemoryRecord(
                        id=rec.id,
                        layer=self.LAYER,
                        source=rec.source,
                        content=proc.model_dump_json(),
                        entities=rec.entities,
                        tags=rec.tags,
                        timestamp=rec.timestamp,
                        expires_at=rec.expires_at,
                    )
                    await self._store.update_memory(updated)
                    logger.info("procedural_marked_stale", record_id=record_id)
                break

    # -- Read -----------------------------------------------------------------

    async def find_procedure(
        self,
        task_description: str,
        *,
        include_stale: bool = False,
        limit: int = 5,
    ) -> list[Procedure]:
        """Find procedures relevant to a task description.

        Uses FTS5 full-text search first, then falls back to keyword
        matching.  Results are sorted by success_count (most proven first).

        Args:
            task_description: What the user wants to do.
            include_stale: Include stale procedures.
            limit: Maximum results.

        Returns:
            List of matching :class:`Procedure` objects.
        """
        # FTS5 search
        fts_results = await self._store.search(
            task_description, tables=["memory"], limit=limit * 3,
        )

        procedural_ids: set[str] = set()
        for result in fts_results:
            if result.record.get("layer") == self.LAYER:
                procedural_ids.add(result.record_id)

        # Fetch full records
        if procedural_ids:
            records = await self._store.query_memory(
                layer=self.LAYER, limit=limit * 3,
            )
            records = [r for r in records if r.id in procedural_ids]
        else:
            # Fallback: keyword matching
            records = await self._store.query_memory(
                layer=self.LAYER, limit=limit * 5,
            )

        results: list[Procedure] = []
        keywords = set(task_description.lower().split())

        for rec in records:
            proc = self._parse_content(rec)
            if proc is None:
                continue
            if proc.stale and not include_stale:
                continue

            # If no FTS hits, do keyword overlap check
            if not procedural_ids:
                pattern_words = set(proc.task_pattern.lower().split())
                overlap = keywords & pattern_words
                if not overlap:
                    continue

            results.append(proc)

        # Sort: non-stale first, then by success_count descending
        results.sort(key=lambda p: (-int(not p.stale), -p.success_count))
        return results[:limit]

    async def get_all_procedures(
        self,
        *,
        include_stale: bool = False,
    ) -> list[Procedure]:
        """Return all stored procedures.

        Args:
            include_stale: Include stale procedures.

        Returns:
            List of :class:`Procedure` objects.
        """
        records = await self._store.query_memory(layer=self.LAYER, limit=1000)

        results: list[Procedure] = []
        for rec in records:
            proc = self._parse_content(rec)
            if proc is None:
                continue
            if proc.stale and not include_stale:
                continue
            results.append(proc)

        return results

    # -- Helpers --------------------------------------------------------------

    async def _find_exact(self, task_pattern: str) -> MemoryRecord | None:
        """Find an existing procedure with the same task pattern."""
        records = await self._store.query_memory(layer=self.LAYER, limit=500)
        pattern_lower = task_pattern.lower()

        for rec in records:
            proc = self._parse_content(rec)
            if proc is not None and proc.task_pattern.lower() == pattern_lower:
                return rec
        return None

    async def _reinforce(
        self,
        record: MemoryRecord,
        source_task_id: str | None = None,
    ) -> MemoryRecord:
        """Increment success count of an existing procedure."""
        proc = self._parse_content(record)
        if proc is None:
            return record

        proc.success_count += 1
        proc.last_used = datetime.now(timezone.utc)
        if source_task_id:
            proc.source_task_ids.append(source_task_id)
        # Reinforcement clears stale flag
        proc.stale = False

        updated = MemoryRecord(
            id=record.id,
            layer=self.LAYER,
            source=record.source,
            content=proc.model_dump_json(),
            entities=record.entities,
            tags=record.tags,
            timestamp=record.timestamp,
            expires_at=record.expires_at,
        )
        await self._store.update_memory(updated)

        logger.debug(
            "procedural_reinforced",
            record_id=record.id,
            success_count=proc.success_count,
        )
        return updated

    @staticmethod
    def _parse_content(record: MemoryRecord) -> Procedure | None:
        """Safely parse a MemoryRecord's content as a Procedure."""
        try:
            return Procedure.model_validate_json(record.content)
        except Exception:
            logger.debug(
                "procedural_parse_failed",
                record_id=record.id,
                content_preview=record.content[:80],
            )
            return None
