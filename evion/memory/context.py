"""Context builder — assembles multi-layer memory into agent context.

Searches episodic, semantic, and procedural memory layers for
information relevant to the current user input, ranks by relevance
and recency, and fits everything within a configurable token budget.

This is perf-critical — it runs before every agent task.
Target: < 100 ms for typical queries.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.core.state import StateStore
from evion.memory.episodic import EpisodicMemory
from evion.memory.procedural import Procedure, ProceduralMemory
from evion.memory.semantic import SemanticMemory, SemanticRecord

__all__ = [
    "ContextBuilder",
    "MemoryContext",
]

logger = structlog.get_logger("evion.memory.context")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class MemoryContext(BaseModel):
    """Structured memory context injected into the agent's system prompt.

    Each section is a human-readable string ready for prompt injection.
    """

    recent_events: str = Field(
        default="",
        description="Summary of recent episodic events",
    )
    relevant_facts: str = Field(
        default="",
        description="Relevant semantic facts",
    )
    known_procedures: str = Field(
        default="",
        description="Known procedures for the current task",
    )
    total_tokens: int = Field(
        default=0,
        description="Estimated token count of the full context",
    )
    build_time_ms: int = Field(
        default=0,
        description="Time taken to build context (milliseconds)",
    )

    def to_prompt(self) -> str:
        """Combine all sections into a single prompt-ready string.

        Empty sections are omitted.
        """
        parts: list[str] = []

        if self.relevant_facts:
            parts.append(f"### Known Facts\n{self.relevant_facts}")

        if self.known_procedures:
            parts.append(f"### Relevant Procedures\n{self.known_procedures}")

        if self.recent_events:
            parts.append(f"### Recent Context\n{self.recent_events}")

        return "\n\n".join(parts)

    @property
    def is_empty(self) -> bool:
        """True if no memory context was assembled."""
        return not (self.recent_events or self.relevant_facts or self.known_procedures)


# ---------------------------------------------------------------------------
# Token estimation
# ---------------------------------------------------------------------------

def _estimate_tokens(text: str) -> int:
    """Estimate token count using chars/4 heuristic (v1).

    This is intentionally simple.  A proper tokenizer (e.g. tiktoken or
    Gemini's token counting API) can replace this later.
    """
    return max(1, len(text) // 4)


# ---------------------------------------------------------------------------
# ContextBuilder
# ---------------------------------------------------------------------------

class ContextBuilder:
    """Builds structured memory context for the agent before each task.

    Searches all three memory layers, ranks results, and stays within
    the configured token budget.

    Usage::

        builder = ContextBuilder(
            episodic=episodic_memory,
            semantic=semantic_memory,
            procedural=procedural_memory,
        )
        ctx = await builder.build_context("what did mom say?", max_tokens=4000)
        prompt_text = ctx.to_prompt()
    """

    # Default budget split: 30% facts, 20% procedures, 50% recent events
    _FACTS_BUDGET_RATIO = 0.30
    _PROCEDURES_BUDGET_RATIO = 0.20
    _EVENTS_BUDGET_RATIO = 0.50

    def __init__(
        self,
        *,
        episodic: EpisodicMemory,
        semantic: SemanticMemory,
        procedural: ProceduralMemory,
    ) -> None:
        self._episodic = episodic
        self._semantic = semantic
        self._procedural = procedural

    async def build_context(
        self,
        user_input: str,
        *,
        max_tokens: int = 4000,
    ) -> MemoryContext:
        """Assemble relevant memory context for the current user input.

        Searches all three layers sequentially (fast with SQLite), ranks
        by relevance, and fits within the token budget.

        Args:
            user_input: The current user message/task.
            max_tokens: Maximum estimated tokens for the assembled context.

        Returns:
            A :class:`MemoryContext` ready for prompt injection.
        """
        start = time.monotonic()

        # Compute per-section budgets
        facts_budget = int(max_tokens * self._FACTS_BUDGET_RATIO)
        procs_budget = int(max_tokens * self._PROCEDURES_BUDGET_RATIO)
        events_budget = int(max_tokens * self._EVENTS_BUDGET_RATIO)

        # Search all three layers
        # (could be parallelised with asyncio.gather — kept sequential for
        #  simplicity in v1 since each is fast with SQLite)
        facts_text = await self._build_facts(user_input, facts_budget)
        procs_text = await self._build_procedures(user_input, procs_budget)
        events_text = await self._build_events(user_input, events_budget)

        # Redistribute unused budget
        facts_tokens = _estimate_tokens(facts_text)
        procs_tokens = _estimate_tokens(procs_text)
        events_tokens = _estimate_tokens(events_text)

        total = facts_tokens + procs_tokens + events_tokens

        build_ms = int((time.monotonic() - start) * 1000)

        ctx = MemoryContext(
            recent_events=events_text,
            relevant_facts=facts_text,
            known_procedures=procs_text,
            total_tokens=total,
            build_time_ms=build_ms,
        )

        logger.debug(
            "context_built",
            total_tokens=total,
            max_tokens=max_tokens,
            build_time_ms=build_ms,
            has_facts=bool(facts_text),
            has_procedures=bool(procs_text),
            has_events=bool(events_text),
        )

        return ctx

    # -- Section builders ------------------------------------------------------

    async def _build_facts(self, query: str, budget_tokens: int) -> str:
        """Search semantic memory and format matching facts."""
        try:
            facts = await self._semantic.lookup(query, limit=10)
        except Exception:
            logger.debug("context_facts_error", exc_info=True)
            return ""

        if not facts:
            return ""

        lines: list[str] = []
        used_tokens = 0

        for fact in facts:
            line = f"- {fact.fact} (confidence: {fact.confidence:.0%})"
            line_tokens = _estimate_tokens(line)
            if used_tokens + line_tokens > budget_tokens:
                break
            lines.append(line)
            used_tokens += line_tokens

        return "\n".join(lines)

    async def _build_procedures(self, query: str, budget_tokens: int) -> str:
        """Search procedural memory and format matching procedures."""
        try:
            procedures = await self._procedural.find_procedure(query, limit=3)
        except Exception:
            logger.debug("context_procedures_error", exc_info=True)
            return ""

        if not procedures:
            return ""

        lines: list[str] = []
        used_tokens = 0

        for proc in procedures:
            header = f"**{proc.task_pattern}** (used {proc.success_count}x)"
            header_tokens = _estimate_tokens(header)
            if used_tokens + header_tokens > budget_tokens:
                break
            lines.append(header)
            used_tokens += header_tokens

            for i, step in enumerate(proc.steps, 1):
                step_line = f"  {i}. {step}"
                step_tokens = _estimate_tokens(step_line)
                if used_tokens + step_tokens > budget_tokens:
                    break
                lines.append(step_line)
                used_tokens += step_tokens

            if proc.tools_used:
                tools_line = f"  Tools: {', '.join(proc.tools_used)}"
                tools_tokens = _estimate_tokens(tools_line)
                if used_tokens + tools_tokens <= budget_tokens:
                    lines.append(tools_line)
                    used_tokens += tools_tokens

        return "\n".join(lines)

    async def _build_events(self, query: str, budget_tokens: int) -> str:
        """Search episodic memory for recent relevant events."""
        try:
            # Recall events related to the query
            events = await self._episodic.recall(
                query,
                since=datetime.now(timezone.utc) - timedelta(days=7),
                limit=10,
            )
        except Exception:
            logger.debug("context_events_error", exc_info=True)
            return ""

        if not events:
            return ""

        lines: list[str] = []
        used_tokens = 0

        for ev in events:
            # Truncate long content
            content = ev.content
            if len(content) > 300:
                content = content[:297] + "..."

            ts = ev.timestamp.strftime("%m/%d %H:%M")
            line = f"- [{ts}] ({ev.source}) {content}"
            line_tokens = _estimate_tokens(line)
            if used_tokens + line_tokens > budget_tokens:
                break
            lines.append(line)
            used_tokens += line_tokens

        return "\n".join(lines)
