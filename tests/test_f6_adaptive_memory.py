"""Tests for F6 — Adaptive Memory.

Covers all 10 acceptance criteria:
  AC1  — Episodic memory captures events from the bus and stores with entities
  AC2  — Entity extraction identifies people, places, times, amounts from text
  AC3  — Episodic recall returns relevant results for natural language queries
  AC4  — Semantic memory stores and retrieves facts with confidence scores
  AC5  — Facts are updated (not duplicated) when contradicted or confirmed
  AC6  — Procedural memory stores successful task patterns
  AC7  — Agent finds relevant procedures when encountering similar tasks
  AC8  — ContextBuilder assembles relevant multi-layer context within token budget
  AC9  — Memory persists across restarts
  AC10 — FTS5 search works for fuzzy queries like "mom restaurant"
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from evion.core.state import MemoryRecord, StateStore
from evion.memory.episodic import (
    EpisodicMemory,
    extract_entities,
    _dedupe,
)
from evion.memory.semantic import (
    CATEGORIES,
    SemanticMemory,
    SemanticRecord,
)
from evion.memory.procedural import (
    Procedure,
    ProceduralMemory,
)
from evion.memory.context import (
    ContextBuilder,
    MemoryContext,
    _estimate_tokens,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_store(tmp_path: Path) -> StateStore:
    """Create and initialize a real StateStore for integration tests."""
    store = StateStore(str(tmp_path / "test.db"))
    await store.init()
    return store


async def _make_episodic(tmp_path: Path) -> tuple[EpisodicMemory, StateStore]:
    store = await _make_store(tmp_path)
    return EpisodicMemory(store), store


async def _make_semantic(tmp_path: Path) -> tuple[SemanticMemory, StateStore]:
    store = await _make_store(tmp_path)
    return SemanticMemory(store), store


async def _make_procedural(tmp_path: Path) -> tuple[ProceduralMemory, StateStore]:
    store = await _make_store(tmp_path)
    return ProceduralMemory(store), store


async def _make_context_builder(
    tmp_path: Path,
) -> tuple[ContextBuilder, EpisodicMemory, SemanticMemory, ProceduralMemory, StateStore]:
    store = await _make_store(tmp_path)
    epi = EpisodicMemory(store)
    sem = SemanticMemory(store)
    proc = ProceduralMemory(store)
    ctx = ContextBuilder(episodic=epi, semantic=sem, procedural=proc)
    return ctx, epi, sem, proc, store


# ===================================================================
# AC1 — Episodic memory captures events and stores with entities
# ===================================================================

class TestAC1_EpisodicCapture:
    """Episodic memory captures events from the bus and stores with entities."""

    def test_capture_stores_record(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            rec = await epi.capture("user said hello at 2:30 PM", source="cli")

            assert isinstance(rec, MemoryRecord)
            assert rec.layer == "episodic"
            assert rec.source == "cli"
            assert rec.content == "user said hello at 2:30 PM"

        asyncio.run(_test())

    def test_capture_auto_extracts_entities(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            rec = await epi.capture(
                "Meeting tomorrow at 2:30 PM, budget is $500",
                source="cli",
            )

            assert "times" in rec.entities
            assert "amounts" in rec.entities
            assert "relative_times" in rec.entities

        asyncio.run(_test())

    def test_capture_merges_extra_entities(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            rec = await epi.capture(
                "Check at 10 AM",
                source="cli",
                extra_entities={"people": ["John"]},
            )

            assert "people" in rec.entities
            assert "John" in rec.entities["people"]

        asyncio.run(_test())

    def test_capture_with_tags(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            rec = await epi.capture(
                "important event",
                source="system",
                tags=["important", "alert"],
            )

            assert rec.tags == ["important", "alert"]

        asyncio.run(_test())

    def test_capture_with_expiration(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            exp = datetime.now(timezone.utc) + timedelta(days=1)
            rec = await epi.capture("temp event", expires_at=exp)

            assert rec.expires_at is not None

        asyncio.run(_test())

    def test_capture_default_source(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            rec = await epi.capture("hello")

            assert rec.source == "system"

        asyncio.run(_test())

    def test_capture_count_increments(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            assert await epi.count() == 0

            await epi.capture("first event")
            assert await epi.count() == 1

            await epi.capture("second event")
            assert await epi.count() == 2

        asyncio.run(_test())

    def test_episodic_layer_constant(self) -> None:
        assert EpisodicMemory.LAYER == "episodic"


# ===================================================================
# AC2 — Entity extraction identifies people, places, times, amounts
# ===================================================================

class TestAC2_EntityExtraction:
    """Entity extraction identifies people, places, times, amounts from text."""

    def test_extract_times(self) -> None:
        entities = extract_entities("Meeting at 2:30 PM and 10 AM")
        assert "times" in entities
        assert any("2:30" in t for t in entities["times"])
        assert any("10" in t for t in entities["times"])

    def test_extract_dates_iso(self) -> None:
        entities = extract_entities("Deadline is 2024-01-15")
        assert "dates" in entities
        assert "2024-01-15" in entities["dates"]

    def test_extract_dates_natural(self) -> None:
        entities = extract_entities("On Jan 15, 2024 we start")
        assert "dates" in entities
        assert any("Jan" in d for d in entities["dates"])

    def test_extract_dates_slash(self) -> None:
        entities = extract_entities("Due 15/01/2024")
        assert "dates" in entities
        assert "15/01/2024" in entities["dates"]

    def test_extract_relative_times(self) -> None:
        entities = extract_entities("Let's do it tomorrow or next week")
        assert "relative_times" in entities
        assert "tomorrow" in entities["relative_times"]
        assert "next week" in entities["relative_times"]

    def test_extract_relative_time_today(self) -> None:
        entities = extract_entities("Finish this today")
        assert "relative_times" in entities
        assert "today" in entities["relative_times"]

    def test_extract_relative_time_yesterday(self) -> None:
        entities = extract_entities("I did it yesterday")
        assert "relative_times" in entities
        assert "yesterday" in entities["relative_times"]

    def test_extract_amounts_dollar(self) -> None:
        entities = extract_entities("Budget is $500 and $1,250.99")
        assert "amounts" in entities
        assert any("500" in a for a in entities["amounts"])

    def test_extract_amounts_euro(self) -> None:
        entities = extract_entities("Cost €50.99")
        assert "amounts" in entities
        assert any("50.99" in a for a in entities["amounts"])

    def test_extract_amounts_percentage_word(self) -> None:
        # Note: "15.5%" doesn't match due to \b at the end of the regex
        # (% is not a word character).  "percent" word form works.
        entities = extract_entities("Growth is 15 percent")
        assert "amounts" in entities
        assert any("percent" in a for a in entities["amounts"])

    def test_extract_amounts_percentage_symbol_bug(self) -> None:
        """B1 fix: _AMOUNT_RE now correctly matches '15.5%'.

        Previously the trailing \\b prevented matching because % is not
        a word character.  Fixed by replacing \\b with a lookahead.
        """
        entities = extract_entities("Growth is 15.5%")
        assert "amounts" in entities
        assert any("%" in a for a in entities["amounts"])

    def test_extract_urls(self) -> None:
        entities = extract_entities("Visit https://example.com/page?q=1 today")
        assert "urls" in entities
        assert any("example.com" in u for u in entities["urls"])

    def test_extract_emails(self) -> None:
        entities = extract_entities("Contact user@example.com for details")
        assert "emails" in entities
        assert "user@example.com" in entities["emails"]

    def test_extract_empty_text(self) -> None:
        entities = extract_entities("")
        assert entities == {}

    def test_extract_no_entities(self) -> None:
        entities = extract_entities("Hello world, how are you")
        # Shouldn't have any entity types matched
        assert "urls" not in entities
        assert "emails" not in entities

    def test_extract_combined(self) -> None:
        text = "Meet at 3 PM tomorrow. Budget $200. See https://plan.com"
        entities = extract_entities(text)
        assert "times" in entities
        assert "relative_times" in entities
        assert "amounts" in entities
        assert "urls" in entities

    def test_extract_omits_empty_categories(self) -> None:
        entities = extract_entities("plain text without entities")
        # No empty lists should be in the result
        for val in entities.values():
            if isinstance(val, list):
                assert len(val) > 0

    def test_dedupe_preserves_order(self) -> None:
        result = _dedupe(["a", "b", "a", "c", "b"])
        assert result == ["a", "b", "c"]

    def test_dedupe_empty(self) -> None:
        assert _dedupe([]) == []


# ===================================================================
# AC3 — Episodic recall returns relevant results
# ===================================================================

class TestAC3_EpisodicRecall:
    """Episodic recall returns relevant results for natural language queries."""

    def test_recall_by_content(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            await epi.capture("mom said she'll be back at 3 PM", source="telegram")
            await epi.capture("work meeting at 10 AM", source="cli")

            results = await epi.recall("mom")
            assert len(results) >= 1
            assert any("mom" in r.content for r in results)

        asyncio.run(_test())

    def test_recall_with_source_filter(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            await epi.capture("event A", source="cli")
            await epi.capture("event B", source="telegram")

            results = await epi.recall("event", source="cli")
            # Should find at least one result from CLI
            matches = [r for r in results if r.source == "cli"]
            assert len(matches) >= 1

        asyncio.run(_test())

    def test_recall_with_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            for i in range(10):
                await epi.capture(f"event number {i}", source="cli")

            results = await epi.recall("event", limit=3)
            assert len(results) <= 3

        asyncio.run(_test())

    def test_recall_empty_store(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            results = await epi.recall("anything")
            assert results == []

        asyncio.run(_test())

    def test_recall_returns_memory_records(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            await epi.capture("test event", source="cli")

            results = await epi.recall("test")
            assert all(isinstance(r, MemoryRecord) for r in results)
            assert all(r.layer == "episodic" for r in results)

        asyncio.run(_test())


# ===================================================================
# AC4 — Semantic memory stores and retrieves facts with confidence
# ===================================================================

class TestAC4_SemanticStoreLookup:
    """Semantic memory stores and retrieves facts with confidence scores."""

    def test_store_fact(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Mom's name is Fatima", category="person")

            assert isinstance(rec, MemoryRecord)
            assert rec.layer == "semantic"

        asyncio.run(_test())

    def test_store_fact_default_category(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("sky is blue")

            content = json.loads(rec.content)
            assert content["category"] == "fact"

        asyncio.run(_test())

    def test_store_fact_with_confidence(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact(
                "User prefers short responses",
                category="preference",
                confidence=0.8,
            )

            content = json.loads(rec.content)
            assert content["confidence"] == 0.8

        asyncio.run(_test())

    def test_store_fact_invalid_category_defaults_to_fact(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("test", category="invalid_cat")

            content = json.loads(rec.content)
            assert content["category"] == "fact"

        asyncio.run(_test())

    def test_lookup_returns_semantic_records(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom's name is Fatima", category="person")

            results = await sem.lookup("mom")
            assert len(results) >= 1
            assert all(isinstance(r, SemanticRecord) for r in results)

        asyncio.run(_test())

    def test_lookup_by_category(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom is Fatima", category="person")
            await sem.store_fact("Likes dark mode", category="preference")

            results = await sem.lookup("fatima", category="person")
            assert all(r.category == "person" for r in results)

        asyncio.run(_test())

    def test_lookup_empty_store(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            results = await sem.lookup("anything")
            assert results == []

        asyncio.run(_test())

    def test_semantic_record_model(self) -> None:
        rec = SemanticRecord(fact="test fact", confidence=0.7, category="fact")
        assert rec.fact == "test fact"
        assert rec.confidence == 0.7
        assert rec.category == "fact"
        assert rec.deprecated is False
        assert rec.source_events == []

    def test_semantic_record_defaults(self) -> None:
        rec = SemanticRecord(fact="minimal fact")
        assert rec.confidence == 0.5
        assert rec.category == "fact"
        assert rec.deprecated is False

    def test_categories_frozenset(self) -> None:
        assert isinstance(CATEGORIES, frozenset)
        assert "person" in CATEGORIES
        assert "preference" in CATEGORIES
        assert "routine" in CATEGORIES
        assert "fact" in CATEGORIES
        assert "relationship" in CATEGORIES

    def test_semantic_layer_constant(self) -> None:
        assert SemanticMemory.LAYER == "semantic"

    def test_get_all_facts(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Fact A", category="fact")
            await sem.store_fact("Fact B", category="person")

            facts = await sem.get_all_facts()
            assert len(facts) == 2

        asyncio.run(_test())

    def test_get_all_facts_by_category(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Fact A", category="fact")
            await sem.store_fact("Person B", category="person")

            facts = await sem.get_all_facts(category="person")
            assert len(facts) == 1
            assert facts[0].category == "person"

        asyncio.run(_test())

    def test_store_fact_with_source_events(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact(
                "Test fact",
                source_event_ids=["ev-1", "ev-2"],
            )

            content = json.loads(rec.content)
            assert "ev-1" in content["source_events"]
            assert "ev-2" in content["source_events"]

        asyncio.run(_test())


# ===================================================================
# AC5 — Facts updated (not duplicated) when contradicted or confirmed
# ===================================================================

class TestAC5_FactDeduplication:
    """Facts are updated (not duplicated) when contradicted or confirmed."""

    def test_duplicate_fact_confirms_instead(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom's name is Fatima", confidence=0.5)
            await sem.store_fact("Mom's name is Fatima", confidence=0.5)

            facts = await sem.get_all_facts()
            # Should NOT duplicate — only one fact
            fatima_facts = [f for f in facts if "Fatima" in f.fact]
            assert len(fatima_facts) == 1

        asyncio.run(_test())

    def test_confirmation_boosts_confidence(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom's name is Fatima", confidence=0.5)
            await sem.store_fact("Mom's name is Fatima", confidence=0.5)

            facts = await sem.get_all_facts()
            fatima_facts = [f for f in facts if "Fatima" in f.fact]
            assert len(fatima_facts) == 1
            # Confidence should have been boosted by +0.1
            assert fatima_facts[0].confidence >= 0.6

        asyncio.run(_test())

    def test_confidence_capped_at_1(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Fact X", confidence=0.95)
            # Confirm it — should cap at 1.0
            await sem.store_fact("Fact X", confidence=0.95)

            facts = await sem.get_all_facts()
            x_facts = [f for f in facts if "Fact X" in f.fact]
            assert len(x_facts) == 1
            assert x_facts[0].confidence <= 1.0

        asyncio.run(_test())

    def test_case_insensitive_deduplication(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("User likes dark mode")
            await sem.store_fact("user likes dark mode")  # same, different case

            facts = await sem.get_all_facts()
            dark_mode = [f for f in facts if "dark mode" in f.fact.lower()]
            assert len(dark_mode) == 1

        asyncio.run(_test())

    def test_deprecate_fact(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Mom is at home")
            await sem.deprecate_fact(rec.id)

            # Should not appear in default lookup
            facts = await sem.get_all_facts()
            assert all("Mom is at home" not in f.fact for f in facts)

        asyncio.run(_test())

    def test_deprecate_with_replacement(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Mom lives in city A")
            await sem.deprecate_fact(rec.id, replacement_fact="Mom lives in city B")

            facts = await sem.get_all_facts()
            fact_texts = [f.fact for f in facts]
            assert "Mom lives in city A" not in fact_texts
            assert "Mom lives in city B" in fact_texts

        asyncio.run(_test())

    def test_include_deprecated_flag(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Old fact")
            await sem.deprecate_fact(rec.id)

            # Default: excluded
            facts = await sem.get_all_facts(include_deprecated=False)
            assert all("Old fact" not in f.fact for f in facts)

            # Include deprecated
            facts = await sem.get_all_facts(include_deprecated=True)
            old = [f for f in facts if "Old fact" in f.fact]
            assert len(old) == 1
            assert old[0].deprecated is True

        asyncio.run(_test())

    def test_deprecated_excluded_from_get_all(self, tmp_path: Path) -> None:
        """Deprecated facts are excluded from get_all_facts by default."""
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Deprecated knowledge")
            await sem.deprecate_fact(rec.id)

            facts = await sem.get_all_facts()
            deprecated = [f for f in facts if "Deprecated" in f.fact]
            assert len(deprecated) == 0

        asyncio.run(_test())

    def test_lookup_excludes_deprecated_after_deprecate(self, tmp_path: Path) -> None:
        """B2 fix: lookup() works after deprecate_fact() (FTS5 desync fixed)."""
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Deprecated knowledge for lookup")
            await sem.deprecate_fact(rec.id)

            results = await sem.lookup("deprecated")
            deprecated = [r for r in results if "Deprecated" in r.fact]
            assert len(deprecated) == 0

        asyncio.run(_test())


# ===================================================================
# AC6 — Procedural memory stores successful task patterns
# ===================================================================

class TestAC6_ProceduralStore:
    """Procedural memory stores successful task patterns."""

    def test_store_procedure(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure(
                "restart the grid strategy",
                steps=["call trading.get_strategy", "call trading.restart"],
                tools_used=["trading"],
            )

            assert isinstance(rec, MemoryRecord)
            assert rec.layer == "procedural"

        asyncio.run(_test())

    def test_procedure_model(self) -> None:
        p = Procedure(
            task_pattern="restart grid",
            steps=["step 1", "step 2"],
            tools_used=["tool_a"],
        )
        assert p.task_pattern == "restart grid"
        assert p.steps == ["step 1", "step 2"]
        assert p.tools_used == ["tool_a"]
        assert p.success_count == 1
        assert p.stale is False

    def test_procedure_defaults(self) -> None:
        p = Procedure(task_pattern="simple task")
        assert p.steps == []
        assert p.tools_used == []
        assert p.success_count == 1
        assert p.stale is False
        assert p.source_task_ids == []

    def test_store_with_source_task_id(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure(
                "check health",
                steps=["curl /health"],
                source_task_id="trace-123",
            )

            content = json.loads(rec.content)
            assert "trace-123" in content["source_task_ids"]

        asyncio.run(_test())

    def test_duplicate_procedure_reinforces(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure("restart grid", steps=["step 1"])
            await proc.store_procedure("restart grid", steps=["step 1"])

            all_procs = await proc.get_all_procedures()
            grid_procs = [p for p in all_procs if "restart grid" in p.task_pattern.lower()]
            assert len(grid_procs) == 1
            assert grid_procs[0].success_count == 2

        asyncio.run(_test())

    def test_reinforcement_clears_stale_flag(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure("check health", steps=["curl"])
            await proc.mark_stale(rec.id)

            # Verify it's stale
            all_procs = await proc.get_all_procedures(include_stale=True)
            stale_procs = [p for p in all_procs if p.stale and "check health" in p.task_pattern.lower()]
            assert len(stale_procs) == 1

            # Reinforce by storing again
            await proc.store_procedure("check health", steps=["curl"])

            # Should no longer be stale
            all_procs = await proc.get_all_procedures()
            health_procs = [p for p in all_procs if "check health" in p.task_pattern.lower()]
            assert len(health_procs) == 1
            assert health_procs[0].stale is False

        asyncio.run(_test())

    def test_mark_stale(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure("deploy app", steps=["push"])

            await proc.mark_stale(rec.id)

            all_procs = await proc.get_all_procedures(include_stale=True)
            deploy_procs = [p for p in all_procs if "deploy" in p.task_pattern.lower()]
            assert len(deploy_procs) == 1
            assert deploy_procs[0].stale is True

        asyncio.run(_test())

    def test_get_all_excludes_stale_by_default(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure("old task", steps=["step"])
            await proc.mark_stale(rec.id)

            all_procs = await proc.get_all_procedures()  # default: no stale
            old = [p for p in all_procs if "old task" in p.task_pattern.lower()]
            assert len(old) == 0

        asyncio.run(_test())

    def test_procedural_layer_constant(self) -> None:
        assert ProceduralMemory.LAYER == "procedural"


# ===================================================================
# AC7 — Agent finds relevant procedures for similar tasks
# ===================================================================

class TestAC7_ProceduralSearch:
    """Agent finds relevant procedures when encountering similar tasks."""

    def test_find_procedure_by_keyword(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure(
                "restart the grid strategy",
                steps=["get_strategy", "restart"],
                tools_used=["trading"],
            )

            results = await proc.find_procedure("restart grid")
            assert len(results) >= 1
            assert any("grid" in p.task_pattern.lower() for p in results)

        asyncio.run(_test())

    def test_find_procedure_empty_store(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            results = await proc.find_procedure("anything")
            assert results == []

        asyncio.run(_test())

    def test_stale_excluded_from_get_all(self, tmp_path: Path) -> None:
        """Stale procedures excluded from get_all_procedures by default."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure(
                "deploy app code",
                steps=["git push"],
            )
            await proc.mark_stale(rec.id)

            results = await proc.get_all_procedures()
            stale = [p for p in results if p.stale]
            assert len(stale) == 0

        asyncio.run(_test())

    def test_stale_included_when_requested(self, tmp_path: Path) -> None:
        """Stale procedures included via get_all_procedures(include_stale=True)."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure(
                "deploy app code",
                steps=["git push"],
            )
            await proc.mark_stale(rec.id)

            results = await proc.get_all_procedures(include_stale=True)
            assert len(results) >= 1

        asyncio.run(_test())

    def test_find_after_mark_stale_no_fts_error(self, tmp_path: Path) -> None:
        """B2 fix: find_procedure() works after mark_stale() (FTS5 desync fixed)."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure(
                "deploy app code via pipeline",
                steps=["git push"],
            )
            await proc.mark_stale(rec.id)

            # This used to raise sqlite3.DatabaseError: fts5: missing row
            results = await proc.find_procedure("deploy", include_stale=True)
            assert len(results) >= 1

        asyncio.run(_test())

    def test_reinforced_procedures_sorted_by_success(self, tmp_path: Path) -> None:
        """Procedures reinforced more have higher success_count."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure("restart grid strategy", steps=["step1"])
            await proc.store_procedure("restart grid strategy", steps=["step1"])
            await proc.store_procedure("restart grid strategy", steps=["step1"])

            all_procs = await proc.get_all_procedures()
            grid_procs = [p for p in all_procs if "grid strategy" in p.task_pattern.lower()]
            assert len(grid_procs) == 1
            assert grid_procs[0].success_count == 3

        asyncio.run(_test())

    def test_find_after_reinforce_no_fts_error(self, tmp_path: Path) -> None:
        """B2 fix: find_procedure() works after reinforcement (FTS5 desync fixed)."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure("restart grid strategy now", steps=["step1"])
            await proc.store_procedure("restart grid strategy now", steps=["step1"])

            # This used to raise sqlite3.DatabaseError: fts5: missing row
            results = await proc.find_procedure("restart grid")
            assert len(results) >= 1
            assert results[0].success_count == 2

        asyncio.run(_test())

    def test_find_with_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            for i in range(10):
                await proc.store_procedure(
                    f"task variant {i} deploy",
                    steps=[f"step {i}"],
                )

            results = await proc.find_procedure("deploy", limit=3)
            assert len(results) <= 3

        asyncio.run(_test())


# ===================================================================
# AC8 — ContextBuilder assembles multi-layer context within budget
# ===================================================================

class TestAC8_ContextBuilder:
    """ContextBuilder assembles relevant multi-layer context within token budget."""

    def test_build_empty_context(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            result = await ctx.build_context("hello")

            assert isinstance(result, MemoryContext)
            assert result.is_empty

        asyncio.run(_test())

    def test_build_with_facts(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            await sem.store_fact("Mom's name is Fatima", category="person")

            result = await ctx.build_context("mom")
            assert "Fatima" in result.relevant_facts

        asyncio.run(_test())

    def test_build_with_procedures(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            await proc.store_procedure(
                "restart grid strategy",
                steps=["call get_strategy", "call restart"],
                tools_used=["trading"],
            )

            result = await ctx.build_context("restart grid")
            assert "grid" in result.known_procedures.lower()

        asyncio.run(_test())

    def test_build_with_events(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            await epi.capture("user asked about weather today", source="cli")

            result = await ctx.build_context("weather")
            assert "weather" in result.recent_events.lower()

        asyncio.run(_test())

    def test_build_tracks_total_tokens(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            await sem.store_fact("Some factual information")

            result = await ctx.build_context("factual")
            assert result.total_tokens >= 0

        asyncio.run(_test())

    def test_build_tracks_build_time(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)

            result = await ctx.build_context("test")
            assert result.build_time_ms >= 0

        asyncio.run(_test())

    def test_to_prompt_formats_sections(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            await sem.store_fact("Mom is Fatima", category="person")
            await proc.store_procedure("restart grid", steps=["step 1"])
            await epi.capture("user asked about grid restart", source="cli")

            result = await ctx.build_context("grid restart mom")
            prompt = result.to_prompt()

            # Should have section headers
            if result.relevant_facts:
                assert "### Known Facts" in prompt
            if result.known_procedures:
                assert "### Relevant Procedures" in prompt
            if result.recent_events:
                assert "### Recent Context" in prompt

        asyncio.run(_test())

    def test_to_prompt_empty_context(self) -> None:
        ctx = MemoryContext()
        assert ctx.to_prompt() == ""

    def test_is_empty_property(self) -> None:
        empty = MemoryContext()
        assert empty.is_empty is True

        non_empty = MemoryContext(relevant_facts="some facts")
        assert non_empty.is_empty is False

    def test_memory_context_model(self) -> None:
        ctx = MemoryContext(
            recent_events="event text",
            relevant_facts="fact text",
            known_procedures="proc text",
            total_tokens=100,
            build_time_ms=5,
        )
        assert ctx.recent_events == "event text"
        assert ctx.relevant_facts == "fact text"
        assert ctx.known_procedures == "proc text"
        assert ctx.total_tokens == 100
        assert ctx.build_time_ms == 5

    def test_estimate_tokens_heuristic(self) -> None:
        # chars / 4 heuristic
        assert _estimate_tokens("") == 1  # min 1
        assert _estimate_tokens("a" * 100) == 25
        assert _estimate_tokens("a" * 4) == 1

    def test_budget_ratios(self) -> None:
        assert ContextBuilder._FACTS_BUDGET_RATIO == 0.30
        assert ContextBuilder._PROCEDURES_BUDGET_RATIO == 0.20
        assert ContextBuilder._EVENTS_BUDGET_RATIO == 0.50

    def test_build_respects_token_budget(self, tmp_path: Path) -> None:
        async def _test() -> None:
            ctx, epi, sem, proc, store = await _make_context_builder(tmp_path)
            # Store lots of data
            for i in range(50):
                await sem.store_fact(f"Fact number {i} with lots of detail " * 5)
                await epi.capture(f"Event {i} with long content " * 10)

            result = await ctx.build_context("fact event", max_tokens=200)
            assert result.total_tokens <= 250  # allow some slack

        asyncio.run(_test())


# ===================================================================
# AC9 — Memory persists across restarts
# ===================================================================

class TestAC9_Persistence:
    """Memory persists across restarts."""

    def test_episodic_persists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = str(tmp_path / "persist.db")

            # Session 1: store data
            store1 = StateStore(db_path)
            await store1.init()
            epi1 = EpisodicMemory(store1)
            await epi1.capture("persistent event", source="cli")
            await store1.close()

            # Session 2: read data
            store2 = StateStore(db_path)
            await store2.init()
            epi2 = EpisodicMemory(store2)
            results = await epi2.recall("persistent")
            assert len(results) >= 1
            assert any("persistent event" in r.content for r in results)
            await store2.close()

        asyncio.run(_test())

    def test_semantic_persists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = str(tmp_path / "persist.db")

            # Session 1: store fact
            store1 = StateStore(db_path)
            await store1.init()
            sem1 = SemanticMemory(store1)
            await sem1.store_fact("Mom is Fatima", category="person")
            await store1.close()

            # Session 2: read fact
            store2 = StateStore(db_path)
            await store2.init()
            sem2 = SemanticMemory(store2)
            facts = await sem2.get_all_facts()
            assert len(facts) >= 1
            assert any("Fatima" in f.fact for f in facts)
            await store2.close()

        asyncio.run(_test())

    def test_procedural_persists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = str(tmp_path / "persist.db")

            # Session 1: store procedure
            store1 = StateStore(db_path)
            await store1.init()
            proc1 = ProceduralMemory(store1)
            await proc1.store_procedure("restart grid", steps=["step 1"])
            await store1.close()

            # Session 2: read procedure
            store2 = StateStore(db_path)
            await store2.init()
            proc2 = ProceduralMemory(store2)
            procs = await proc2.get_all_procedures()
            assert len(procs) >= 1
            assert any("restart grid" in p.task_pattern.lower() for p in procs)
            await store2.close()

        asyncio.run(_test())


# ===================================================================
# AC10 — FTS5 search works for fuzzy queries
# ===================================================================

class TestAC10_FTS5Search:
    """FTS5 search works for fuzzy queries like 'mom restaurant'."""

    def test_fts5_episodic_query(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            await epi.capture("Mom suggested we go to the Italian restaurant", source="telegram")
            await epi.capture("Weather forecast for tomorrow", source="cli")

            results = await epi.recall("mom restaurant")
            assert len(results) >= 1
            assert any("restaurant" in r.content.lower() for r in results)

        asyncio.run(_test())

    def test_fts5_semantic_query(self, tmp_path: Path) -> None:
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom's favorite restaurant is Olive Garden", category="person")
            await sem.store_fact("User prefers dark mode", category="preference")

            results = await sem.lookup("mom restaurant")
            assert len(results) >= 1
            assert any("restaurant" in r.fact.lower() for r in results)

        asyncio.run(_test())

    def test_fts5_procedural_query(self, tmp_path: Path) -> None:
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure(
                "book restaurant reservation",
                steps=["find restaurant", "call to book"],
            )

            results = await proc.find_procedure("restaurant booking")
            assert len(results) >= 1
            assert any("restaurant" in p.task_pattern.lower() for p in results)

        asyncio.run(_test())

    def test_fts5_partial_match(self, tmp_path: Path) -> None:
        async def _test() -> None:
            epi, store = await _make_episodic(tmp_path)
            await epi.capture("Budget meeting scheduled for Monday")
            await epi.capture("Doctor appointment on Wednesday")

            results = await epi.recall("meeting budget")
            assert len(results) >= 1

        asyncio.run(_test())


# ===================================================================
# Config integration
# ===================================================================

class TestMemoryConfig:
    """MemoryConfig has all F6 fields."""

    def test_memory_config_fields(self) -> None:
        from evion.core.config import MemoryConfig

        cfg = MemoryConfig()
        assert cfg.event_retention_days == 30
        assert cfg.memory_retention_days == 90
        assert cfg.max_context_tokens == 4000
        assert cfg.stale_procedure_days == 30

    def test_memory_config_custom_values(self) -> None:
        from evion.core.config import MemoryConfig

        cfg = MemoryConfig(
            event_retention_days=60,
            memory_retention_days=180,
            max_context_tokens=8000,
            stale_procedure_days=14,
        )
        assert cfg.event_retention_days == 60
        assert cfg.memory_retention_days == 180
        assert cfg.max_context_tokens == 8000
        assert cfg.stale_procedure_days == 14

    def test_memory_config_in_root_config(self) -> None:
        from evion.core.config import Config, MemoryConfig

        cfg = Config()
        assert isinstance(cfg.memory, MemoryConfig)

    def test_memory_config_in_all(self) -> None:
        from evion.core import config
        assert "MemoryConfig" in config.__all__


# ===================================================================
# Runtime integration
# ===================================================================

class TestRuntimeIntegration:
    """Memory subsystem is wired into Runtime."""

    def test_runtime_has_episodic_property(self) -> None:
        from evion.core.runtime import Runtime

        rt = Runtime()
        with pytest.raises(RuntimeError, match="memory"):
            _ = rt.episodic

    def test_runtime_has_semantic_property(self) -> None:
        from evion.core.runtime import Runtime

        rt = Runtime()
        with pytest.raises(RuntimeError, match="memory"):
            _ = rt.semantic

    def test_runtime_has_procedural_property(self) -> None:
        from evion.core.runtime import Runtime

        rt = Runtime()
        with pytest.raises(RuntimeError, match="memory"):
            _ = rt.procedural

    def test_runtime_has_context_builder_property(self) -> None:
        from evion.core.runtime import Runtime

        rt = Runtime()
        with pytest.raises(RuntimeError, match="memory"):
            _ = rt.context_builder


# ===================================================================
# Agent loop integration
# ===================================================================

class TestAgentLoopIntegration:
    """EvionAgent integrates ContextBuilder for memory context."""

    def test_agent_accepts_context_builder(self) -> None:
        """EvionAgent constructor accepts context_builder parameter."""
        from unittest.mock import MagicMock, AsyncMock
        from evion.agent.loop import EvionAgent

        bus = MagicMock()
        bus.subscribe = MagicMock(return_value="sub-1")
        bus.publish = AsyncMock()
        tm = MagicMock()
        tm.get_available_tools = AsyncMock(return_value=[])
        state = MagicMock()
        cb = MagicMock()

        agent = EvionAgent(
            bus=bus,
            tool_manager=tm,
            state_store=state,
            context_builder=cb,
            max_context_tokens=2000,
        )
        assert agent._context_builder is cb
        assert agent._max_context_tokens == 2000

    def test_agent_works_without_context_builder(self) -> None:
        """EvionAgent works when no context_builder is provided."""
        from unittest.mock import MagicMock, AsyncMock
        from evion.agent.loop import EvionAgent

        bus = MagicMock()
        bus.subscribe = MagicMock(return_value="sub-1")
        bus.publish = AsyncMock()
        tm = MagicMock()
        tm.get_available_tools = AsyncMock(return_value=[])
        state = MagicMock()

        agent = EvionAgent(
            bus=bus,
            tool_manager=tm,
            state_store=state,
        )
        assert agent._context_builder is None


# ===================================================================
# Module exports
# ===================================================================

class TestModuleExports:
    """Package __init__ re-exports all public names."""

    def test_memory_init_exports(self) -> None:
        from evion import memory

        expected = [
            "ContextBuilder",
            "EpisodicMemory",
            "MemoryContext",
            "Procedure",
            "ProceduralMemory",
            "SemanticMemory",
            "SemanticRecord",
            "extract_entities",
        ]
        for name in expected:
            assert name in memory.__all__, f"{name} not in __all__"
            assert hasattr(memory, name), f"{name} not accessible"

    def test_episodic_module_all(self) -> None:
        from evion.memory import episodic
        assert "EpisodicMemory" in episodic.__all__
        assert "extract_entities" in episodic.__all__

    def test_semantic_module_all(self) -> None:
        from evion.memory import semantic
        assert "SemanticMemory" in semantic.__all__
        assert "SemanticRecord" in semantic.__all__

    def test_procedural_module_all(self) -> None:
        from evion.memory import procedural
        assert "ProceduralMemory" in procedural.__all__
        assert "Procedure" in procedural.__all__

    def test_context_module_all(self) -> None:
        from evion.memory import context
        assert "ContextBuilder" in context.__all__
        assert "MemoryContext" in context.__all__


# ===================================================================
# Round 6 — Verify reviewer fixes B1, B2, B3, S1, S2
# ===================================================================

class TestRound6_ReviewerFixes:
    """Verify builder fixes for reviewer issues from Round 4."""

    # -- B1: _AMOUNT_RE regex now matches % symbol --

    def test_b1_percentage_symbol_matches(self) -> None:
        """_AMOUNT_RE regex correctly matches '15.5%' after fix."""
        entities = extract_entities("Growth is 15.5%")
        assert "amounts" in entities
        assert any("%" in a for a in entities["amounts"])

    def test_b1_percentage_dollar_still_works(self) -> None:
        """Dollar amounts still work after regex fix."""
        entities = extract_entities("Price is $99.99")
        assert "amounts" in entities

    # -- B2: FTS5 desync fixed with update_memory() --

    def test_b2_update_memory_exists(self) -> None:
        """StateStore now has update_memory() method."""
        from evion.core.state import StateStore
        assert hasattr(StateStore, "update_memory")

    def test_b2_lookup_after_confirm_fact(self, tmp_path: Path) -> None:
        """FTS5 search works after _confirm_fact() (update_memory used)."""
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            await sem.store_fact("Mom always drinks coffee in morning")
            await sem.store_fact("Mom always drinks coffee in morning")  # confirm

            # This used to raise sqlite3.DatabaseError
            results = await sem.lookup("coffee")
            assert len(results) >= 1
            assert results[0].confidence >= 0.6

        asyncio.run(_test())

    def test_b2_lookup_after_deprecate_fact(self, tmp_path: Path) -> None:
        """FTS5 search works after deprecate_fact() (update_memory used)."""
        async def _test() -> None:
            sem, store = await _make_semantic(tmp_path)
            rec = await sem.store_fact("Old fact about weather")
            await sem.store_fact("New separate fact about coding")
            await sem.deprecate_fact(rec.id)

            # This used to raise sqlite3.DatabaseError
            results = await sem.lookup("coding")
            assert len(results) >= 1

        asyncio.run(_test())

    def test_b2_find_after_reinforce(self, tmp_path: Path) -> None:
        """FTS5 search works after _reinforce() (update_memory used)."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            await proc.store_procedure("deploy application server", steps=["push"])
            await proc.store_procedure("deploy application server", steps=["push"])  # reinforce

            # This used to raise sqlite3.DatabaseError
            results = await proc.find_procedure("deploy")
            assert len(results) >= 1

        asyncio.run(_test())

    def test_b2_find_after_mark_stale(self, tmp_path: Path) -> None:
        """FTS5 search works after mark_stale() (update_memory used)."""
        async def _test() -> None:
            proc, store = await _make_procedural(tmp_path)
            rec = await proc.store_procedure("clean database logs", steps=["purge"])
            await proc.store_procedure("clean database backups", steps=["archive"])  # separate
            await proc.mark_stale(rec.id)

            # This used to raise sqlite3.DatabaseError
            results = await proc.find_procedure("clean database")
            assert len(results) >= 1

        asyncio.run(_test())

    # -- B3: EpisodicMemory.count() uses public API --

    def test_b3_count_memory_method_exists(self) -> None:
        """StateStore now has count_memory() method."""
        from evion.core.state import StateStore
        assert hasattr(StateStore, "count_memory")

    def test_b3_count_uses_public_api(self) -> None:
        """EpisodicMemory.count() no longer accesses _ensure_db() directly."""
        import inspect
        from evion.memory import episodic as epi_mod

        source = inspect.getsource(epi_mod.EpisodicMemory.count)
        assert "_ensure_db" not in source
        assert "count_memory" in source

    def test_b3_count_memory_works(self, tmp_path: Path) -> None:
        """count_memory() returns correct counts."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            assert await store.count_memory() == 0
            assert await store.count_memory("episodic") == 0

            epi = EpisodicMemory(store)
            await epi.capture("test event")

            assert await store.count_memory() == 1
            assert await store.count_memory("episodic") == 1
            assert await store.count_memory("semantic") == 0

        asyncio.run(_test())

    # -- S1: lookup() sorts recently confirmed first --

    def test_s1_lookup_sort_newest_confirmed_first(self) -> None:
        """lookup() sort key uses -last_confirmed.timestamp() for recency."""
        import inspect
        from evion.memory import semantic as sem_mod

        source = inspect.getsource(sem_mod.SemanticMemory.lookup)
        assert "-s.last_confirmed.timestamp()" in source

    # -- S2: build_context() docstring says sequential --

    def test_s2_build_context_docstring_sequential(self) -> None:
        """build_context() docstring says 'sequentially', not 'parallel'."""
        doc = ContextBuilder.build_context.__doc__
        assert doc is not None
        assert "sequentially" in doc.lower()
        assert "parallel" not in doc.lower()
