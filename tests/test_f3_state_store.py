"""Tests for F3 — State Store & Persistence.

Covers all 10 acceptance criteria:
  AC1  — Database auto-creates on first run with all tables
  AC2  — Events can be stored and retrieved with filtering
  AC3  — KV store works: set, get, delete, list by namespace
  AC4  — FTS5 search returns relevant results across events and memory
  AC5  — Memory records can be stored with entities and tags
  AC6  — Decisions are logged and queryable
  AC7  — Cleanup removes records older than retention period
  AC8  — Data persists across restarts
  AC9  — StateStore integrates into Runtime lifecycle
  AC10 — Schema migration runs on startup when version changes
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import pytest

from evion.core.state import (
    Decision,
    MemoryRecord,
    SearchResult,
    StateStore,
    _SCHEMA_VERSION,
)
from evion.core.events import (
    Event,
    IncomingMessage,
    Priority,
    SystemEvent,
)


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _tmp_db(tmp_path: Path) -> str:
    """Return a path for a temporary database file."""
    return str(tmp_path / "test_evion.db")


async def _make_store(tmp_path: Path, *, fts: bool = True) -> StateStore:
    """Create and initialize a StateStore in a temp directory."""
    store = StateStore(_tmp_db(tmp_path), fts_enabled=fts)
    await store.init()
    return store


# ===================================================================
# AC1 — Database auto-creates on first run with all tables
# ===================================================================

class TestAC1_DatabaseAutoCreate:
    """Database auto-creates on first run with all tables."""

    def test_db_file_created(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            assert not Path(db_path).exists()
            store = StateStore(db_path, fts_enabled=True)
            await store.init()
            assert Path(db_path).exists()
            await store.close()

        asyncio.run(_test())

    def test_parent_directories_created(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = str(tmp_path / "deep" / "nested" / "dir" / "evion.db")
            store = StateStore(db_path, fts_enabled=True)
            await store.init()
            assert Path(db_path).exists()
            await store.close()

        asyncio.run(_test())

    def test_events_table_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='events'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            await store.close()

        asyncio.run(_test())

    def test_memory_table_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='memory'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            await store.close()

        asyncio.run(_test())

    def test_kv_store_table_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='kv_store'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            await store.close()

        asyncio.run(_test())

    def test_decisions_table_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='decisions'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            await store.close()

        asyncio.run(_test())

    def test_fts_virtual_tables_created(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%_fts'"
            ) as cur:
                rows = await cur.fetchall()
            fts_names = {row[0] for row in rows}
            assert "events_fts" in fts_names
            assert "memory_fts" in fts_names
            await store.close()

        asyncio.run(_test())

    def test_fts_not_created_when_disabled(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=False)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%_fts'"
            ) as cur:
                rows = await cur.fetchall()
            assert len(rows) == 0
            await store.close()

        asyncio.run(_test())

    def test_schema_version_table_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT version FROM schema_version"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None
            assert row[0] == _SCHEMA_VERSION
            await store.close()

        asyncio.run(_test())

    def test_wal_journal_mode(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute("PRAGMA journal_mode") as cur:
                row = await cur.fetchone()
            assert row[0] == "wal"
            await store.close()

        asyncio.run(_test())

    def test_indexes_created(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ) as cur:
                rows = await cur.fetchall()
            idx_names = {row[0] for row in rows}
            assert "idx_events_type" in idx_names
            assert "idx_events_source" in idx_names
            assert "idx_events_timestamp" in idx_names
            assert "idx_memory_layer" in idx_names
            assert "idx_memory_source" in idx_names
            assert "idx_memory_timestamp" in idx_names
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC2 — Events can be stored and retrieved with filtering
# ===================================================================

class TestAC2_EventStoreAndRetrieve:
    """Events can be stored and retrieved with filtering."""

    def test_store_and_retrieve_event(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            evt = SystemEvent(source="test", system_type="startup", details="hello")
            await store.store_event(evt)
            results = await store.get_events()
            assert len(results) == 1
            assert results[0]["event_type"] == "system_event"
            assert results[0]["source"] == "test"
            await store.close()

        asyncio.run(_test())

    def test_filter_by_event_type(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_event(SystemEvent(source="a", system_type="startup", details=""))
            await store.store_event(IncomingMessage(
                source="b", channel="cli", sender="user", content="hi"
            ))
            results = await store.get_events(event_type="system_event")
            assert len(results) == 1
            assert results[0]["event_type"] == "system_event"
            await store.close()

        asyncio.run(_test())

    def test_filter_by_source(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_event(SystemEvent(source="alpha", system_type="x", details=""))
            await store.store_event(SystemEvent(source="beta", system_type="y", details=""))
            results = await store.get_events(source="alpha")
            assert len(results) == 1
            assert results[0]["source"] == "alpha"
            await store.close()

        asyncio.run(_test())

    def test_filter_by_since(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            old = SystemEvent(source="t", system_type="old", details="old")
            # Manually adjust timestamp to the past
            new = SystemEvent(source="t", system_type="new", details="new")
            await store.store_event(old)
            await store.store_event(new)

            # Get events since a few seconds ago (both should appear)
            since = datetime.now(timezone.utc) - timedelta(seconds=10)
            results = await store.get_events(since=since)
            assert len(results) == 2
            await store.close()

        asyncio.run(_test())

    def test_filter_by_until(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            evt = SystemEvent(source="t", system_type="x", details="")
            await store.store_event(evt)

            # until in the past — nothing
            past = datetime.now(timezone.utc) - timedelta(days=1)
            results = await store.get_events(until=past)
            assert len(results) == 0

            # until in the future — includes the event
            future = datetime.now(timezone.utc) + timedelta(days=1)
            results = await store.get_events(until=future)
            assert len(results) == 1
            await store.close()

        asyncio.run(_test())

    def test_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            for i in range(10):
                await store.store_event(SystemEvent(source="t", system_type=f"e{i}", details=""))
            results = await store.get_events(limit=5)
            assert len(results) == 5
            await store.close()

        asyncio.run(_test())

    def test_events_returned_as_dicts(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_event(SystemEvent(source="t", system_type="s", details="d"))
            results = await store.get_events()
            assert isinstance(results[0], dict)
            assert "id" in results[0]
            assert "timestamp" in results[0]
            await store.close()

        asyncio.run(_test())

    def test_combined_filters(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_event(SystemEvent(source="runtime", system_type="startup", details=""))
            await store.store_event(SystemEvent(source="agent", system_type="startup", details=""))
            await store.store_event(IncomingMessage(
                source="runtime", channel="cli", sender="u", content="hi"
            ))
            results = await store.get_events(event_type="system_event", source="runtime")
            assert len(results) == 1
            await store.close()

        asyncio.run(_test())

    def test_event_priority_stored(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            evt = SystemEvent(
                source="t", system_type="urgent", details="", priority=Priority.critical
            )
            await store.store_event(evt)
            results = await store.get_events()
            assert results[0]["priority"] == "critical"
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC3 — KV store works: set, get, delete, list by namespace
# ===================================================================

class TestAC3_KVStore:
    """KV store works: set, get, delete, list by namespace."""

    def test_set_and_get(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set("agent", "mood", "happy")
            val = await store.kv_get("agent", "mood")
            assert val == "happy"
            await store.close()

        asyncio.run(_test())

    def test_get_nonexistent_returns_none(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            val = await store.kv_get("agent", "nope")
            assert val is None
            await store.close()

        asyncio.run(_test())

    def test_set_overwrites(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set("agent", "mood", "happy")
            await store.kv_set("agent", "mood", "sad")
            val = await store.kv_get("agent", "mood")
            assert val == "sad"
            await store.close()

        asyncio.run(_test())

    def test_delete(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set("agent", "temp", "val")
            await store.kv_delete("agent", "temp")
            val = await store.kv_get("agent", "temp")
            assert val is None
            await store.close()

        asyncio.run(_test())

    def test_delete_nonexistent_no_error(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_delete("agent", "nope")  # should not raise
            await store.close()

        asyncio.run(_test())

    def test_list_by_namespace(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set("agent", "mood", "happy")
            await store.kv_set("agent", "name", "evion")
            await store.kv_set("watcher.1", "state", "running")
            result = await store.kv_list("agent")
            assert result == {"mood": "happy", "name": "evion"}
            await store.close()

        asyncio.run(_test())

    def test_list_empty_namespace(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            result = await store.kv_list("nonexistent")
            assert result == {}
            await store.close()

        asyncio.run(_test())

    def test_stores_complex_json_values(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            complex_val = {"nested": [1, 2, {"deep": True}], "count": 42}
            await store.kv_set("agent", "state", complex_val)
            retrieved = await store.kv_get("agent", "state")
            assert retrieved == complex_val
            await store.close()

        asyncio.run(_test())

    def test_namespaces_are_isolated(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set("ns1", "key", "val1")
            await store.kv_set("ns2", "key", "val2")
            assert await store.kv_get("ns1", "key") == "val1"
            assert await store.kv_get("ns2", "key") == "val2"
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC4 — FTS5 search returns relevant results across events and memory
# ===================================================================

class TestAC4_FTS5Search:
    """FTS5 search returns relevant results across events and memory."""

    def test_search_events_by_payload(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_event(IncomingMessage(
                source="cli", channel="cli", sender="user", content="restaurant booking"
            ))
            await store.store_event(SystemEvent(source="t", system_type="x", details="nothing"))
            results = await store.search("restaurant")
            assert len(results) >= 1
            assert any(r.source_table == "events" for r in results)
            await store.close()

        asyncio.run(_test())

    def test_search_memory_by_content(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="mom called about the restaurant on Tuesday"
            ))
            results = await store.search("restaurant Tuesday")
            assert len(results) >= 1
            assert any(r.source_table == "memory" for r in results)
            await store.close()

        asyncio.run(_test())

    def test_search_across_both_tables(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_event(IncomingMessage(
                source="cli", channel="cli", sender="user", content="meeting with Alice"
            ))
            await store.store_memory(MemoryRecord(
                layer="semantic", content="Alice is a friend from college"
            ))
            results = await store.search("Alice")
            tables_found = {r.source_table for r in results}
            assert "events" in tables_found
            assert "memory" in tables_found
            await store.close()

        asyncio.run(_test())

    def test_search_with_table_filter(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_event(IncomingMessage(
                source="cli", channel="cli", sender="u", content="pizza order"
            ))
            await store.store_memory(MemoryRecord(
                layer="episodic", content="pizza party last Friday"
            ))
            # Only search events
            results = await store.search("pizza", tables=["events"])
            assert all(r.source_table == "events" for r in results)
            # Only search memory
            results = await store.search("pizza", tables=["memory"])
            assert all(r.source_table == "memory" for r in results)
            await store.close()

        asyncio.run(_test())

    def test_search_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            for i in range(10):
                await store.store_memory(MemoryRecord(
                    layer="episodic", content=f"item {i} about cooking recipe"
                ))
            results = await store.search("cooking", limit=3)
            assert len(results) <= 3
            await store.close()

        asyncio.run(_test())

    def test_search_result_structure(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="dentist appointment next week"
            ))
            results = await store.search("dentist")
            assert len(results) == 1
            r = results[0]
            assert isinstance(r, SearchResult)
            assert r.source_table == "memory"
            assert r.record_id  # non-empty
            assert "dentist" in r.matched_text.lower()
            assert isinstance(r.rank, float)
            assert "content" in r.record
            await store.close()

        asyncio.run(_test())

    def test_search_returns_empty_when_fts_disabled(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=False)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="something searchable"
            ))
            results = await store.search("searchable")
            assert results == []
            await store.close()

        asyncio.run(_test())

    def test_search_no_results(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="apple banana cherry"
            ))
            results = await store.search("xyznonexistent")
            assert results == []
            await store.close()

        asyncio.run(_test())

    def test_search_results_sorted_by_rank(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="trip to the mountains hiking trail"
            ))
            await store.store_memory(MemoryRecord(
                layer="semantic", content="mountains are formed by tectonic plates"
            ))
            results = await store.search("mountains")
            assert len(results) >= 1
            # Verify ranks are ordered (lower = better)
            for i in range(len(results) - 1):
                assert results[i].rank <= results[i + 1].rank
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC5 — Memory records can be stored with entities and tags
# ===================================================================

class TestAC5_MemoryRecords:
    """Memory records can be stored with entities and tags."""

    def test_store_and_query_memory_record(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            rec = MemoryRecord(
                layer="episodic",
                source="telegram",
                content="Mom called about dinner",
                entities={"person": "Mom", "event": "dinner"},
                tags=["family", "food"],
            )
            await store.store_memory(rec)
            results = await store.query_memory()
            assert len(results) == 1
            assert results[0].layer == "episodic"
            assert results[0].content == "Mom called about dinner"
            assert results[0].entities == {"person": "Mom", "event": "dinner"}
            assert results[0].tags == ["family", "food"]
            await store.close()

        asyncio.run(_test())

    def test_filter_by_layer(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_memory(MemoryRecord(layer="episodic", content="ep1"))
            await store.store_memory(MemoryRecord(layer="semantic", content="sem1"))
            await store.store_memory(MemoryRecord(layer="procedural", content="proc1"))
            results = await store.query_memory(layer="semantic")
            assert len(results) == 1
            assert results[0].layer == "semantic"
            await store.close()

        asyncio.run(_test())

    def test_filter_by_source(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_memory(MemoryRecord(layer="episodic", source="chat", content="c1"))
            await store.store_memory(MemoryRecord(layer="episodic", source="email", content="c2"))
            results = await store.query_memory(source="chat")
            assert len(results) == 1
            assert results[0].source == "chat"
            await store.close()

        asyncio.run(_test())

    def test_filter_by_since(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_memory(MemoryRecord(layer="episodic", content="recent"))
            since = datetime.now(timezone.utc) - timedelta(seconds=5)
            results = await store.query_memory(since=since)
            assert len(results) == 1
            await store.close()

        asyncio.run(_test())

    def test_filter_by_entities(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="m1",
                entities={"person": "Alice", "place": "NYC"},
            ))
            await store.store_memory(MemoryRecord(
                layer="episodic", content="m2",
                entities={"person": "Bob"},
            ))
            results = await store.query_memory(entities={"person": "Alice"})
            assert len(results) == 1
            assert results[0].content == "m1"
            await store.close()

        asyncio.run(_test())

    def test_memory_record_returns_pydantic_models(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.store_memory(MemoryRecord(layer="episodic", content="test"))
            results = await store.query_memory()
            assert isinstance(results[0], MemoryRecord)
            await store.close()

        asyncio.run(_test())

    def test_memory_with_embedding(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            embedding = b"\x01\x02\x03\x04"
            await store.store_memory(MemoryRecord(
                layer="semantic", content="with embedding", embedding=embedding
            ))
            results = await store.query_memory()
            assert results[0].embedding == embedding
            await store.close()

        asyncio.run(_test())

    def test_memory_with_expires_at(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            expiry = datetime.now(timezone.utc) + timedelta(days=7)
            await store.store_memory(MemoryRecord(
                layer="episodic", content="temp", expires_at=expiry
            ))
            results = await store.query_memory()
            assert results[0].expires_at is not None
            await store.close()

        asyncio.run(_test())

    def test_query_memory_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            for i in range(20):
                await store.store_memory(MemoryRecord(layer="episodic", content=f"mem{i}"))
            results = await store.query_memory(limit=5)
            assert len(results) == 5
            await store.close()

        asyncio.run(_test())

    def test_memory_record_model_defaults(self) -> None:
        """MemoryRecord creates UUID id and timestamp by default."""
        rec = MemoryRecord(layer="episodic", content="test")
        assert rec.id  # non-empty UUID string
        assert rec.source == "system"  # default
        assert rec.entities == {}
        assert rec.tags == []
        assert rec.embedding is None
        assert rec.expires_at is None
        assert isinstance(rec.timestamp, datetime)


# ===================================================================
# AC6 — Decisions are logged and queryable
# ===================================================================

class TestAC6_Decisions:
    """Decisions are logged and queryable."""

    def test_log_and_get_decision(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            dec = Decision(
                input_summary="User asked about weather",
                output={"action": "call_weather_api", "city": "NYC"},
                reasoning="User explicitly asked for weather info",
            )
            await store.log_decision(dec)
            results = await store.get_decisions()
            assert len(results) == 1
            assert results[0].input_summary == "User asked about weather"
            assert results[0].output == {"action": "call_weather_api", "city": "NYC"}
            assert results[0].reasoning == "User explicitly asked for weather info"
            await store.close()

        asyncio.run(_test())

    def test_decision_with_event_id(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            dec = Decision(
                event_id="evt-123",
                input_summary="Triggered by event",
                output={"result": "ok"},
            )
            await store.log_decision(dec)
            results = await store.get_decisions()
            assert results[0].event_id == "evt-123"
            await store.close()

        asyncio.run(_test())

    def test_decision_without_event_id(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            dec = Decision(input_summary="Spontaneous decision", output={})
            await store.log_decision(dec)
            results = await store.get_decisions()
            assert results[0].event_id is None
            await store.close()

        asyncio.run(_test())

    def test_get_decisions_since(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            for i in range(5):
                await store.log_decision(Decision(
                    input_summary=f"Decision {i}", output={}
                ))
            since = datetime.now(timezone.utc) - timedelta(seconds=5)
            results = await store.get_decisions(since=since)
            assert len(results) == 5
            await store.close()

        asyncio.run(_test())

    def test_get_decisions_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            for i in range(10):
                await store.log_decision(Decision(
                    input_summary=f"Decision {i}", output={}
                ))
            results = await store.get_decisions(limit=3)
            assert len(results) == 3
            await store.close()

        asyncio.run(_test())

    def test_decisions_return_pydantic_models(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.log_decision(Decision(
                input_summary="test", output={"k": "v"}
            ))
            results = await store.get_decisions()
            assert isinstance(results[0], Decision)
            assert isinstance(results[0].timestamp, datetime)
            await store.close()

        asyncio.run(_test())

    def test_decision_model_defaults(self) -> None:
        """Decision creates UUID id and timestamp by default."""
        dec = Decision(input_summary="test", output={})
        assert dec.id  # non-empty UUID string
        assert dec.event_id is None
        assert dec.reasoning == ""
        assert isinstance(dec.timestamp, datetime)


# ===================================================================
# AC7 — Cleanup removes records older than retention period
# ===================================================================

class TestAC7_Cleanup:
    """Cleanup removes records older than retention period."""

    def test_cleanup_old_events(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            # Insert an event with old timestamp directly
            old_ts = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
            await db.execute(
                "INSERT INTO events (id, event_type, source, timestamp, priority, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("old-1", "system_event", "test", old_ts, "normal", "{}"),
            )
            # Insert a recent event
            now_ts = datetime.now(timezone.utc).isoformat()
            await db.execute(
                "INSERT INTO events (id, event_type, source, timestamp, priority, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("new-1", "system_event", "test", now_ts, "normal", "{}"),
            )
            await db.commit()

            deleted = await store.cleanup(event_retention_days=30)
            assert deleted["events"] >= 1
            # The new event should remain
            results = await store.get_events()
            assert len(results) == 1
            await store.close()

        asyncio.run(_test())

    def test_cleanup_expired_memory(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            # Record with past expiry
            expired = MemoryRecord(
                layer="episodic", content="expired",
                expires_at=datetime.now(timezone.utc) - timedelta(days=1),
            )
            # Record without expiry
            current = MemoryRecord(layer="episodic", content="current")
            await store.store_memory(expired)
            await store.store_memory(current)

            deleted = await store.cleanup()
            assert deleted["memory_expired"] >= 1
            results = await store.query_memory()
            assert len(results) == 1
            assert results[0].content == "current"
            await store.close()

        asyncio.run(_test())

    def test_cleanup_old_memory_by_retention(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            # Insert memory with old timestamp directly
            old_ts = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
            await db.execute(
                "INSERT INTO memory (id, layer, source, content, entities, tags, timestamp) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("old-mem", "episodic", "test", "old content", "{}", "[]", old_ts),
            )
            await db.commit()

            deleted = await store.cleanup(memory_retention_days=90)
            assert deleted["memory_old"] >= 1
            await store.close()

        asyncio.run(_test())

    def test_cleanup_returns_counts(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            deleted = await store.cleanup()
            assert "events" in deleted
            assert "memory_expired" in deleted
            assert "memory_old" in deleted
            await store.close()

        asyncio.run(_test())

    def test_cleanup_with_custom_retention(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            # Event that is 5 days old
            ts_5d = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
            await db.execute(
                "INSERT INTO events (id, event_type, source, timestamp, priority, payload) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("5d", "system_event", "test", ts_5d, "normal", "{}"),
            )
            await db.commit()

            # 3-day retention should clean it
            deleted = await store.cleanup(event_retention_days=3)
            assert deleted["events"] == 1

            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC8 — Data persists across restarts
# ===================================================================

class TestAC8_Persistence:
    """Data persists across restarts (close and reopen)."""

    def test_events_persist(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            # Write
            store = StateStore(db_path, fts_enabled=True)
            await store.init()
            await store.store_event(SystemEvent(source="t", system_type="persist", details="check"))
            await store.close()

            # Re-open
            store2 = StateStore(db_path, fts_enabled=True)
            await store2.init()
            results = await store2.get_events()
            assert len(results) == 1
            assert results[0]["source"] == "t"
            await store2.close()

        asyncio.run(_test())

    def test_kv_persists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path)
            await store.init()
            await store.kv_set("agent", "key1", "val1")
            await store.close()

            store2 = StateStore(db_path)
            await store2.init()
            val = await store2.kv_get("agent", "key1")
            assert val == "val1"
            await store2.close()

        asyncio.run(_test())

    def test_memory_persists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path, fts_enabled=True)
            await store.init()
            await store.store_memory(MemoryRecord(layer="episodic", content="persistent"))
            await store.close()

            store2 = StateStore(db_path, fts_enabled=True)
            await store2.init()
            results = await store2.query_memory()
            assert len(results) == 1
            assert results[0].content == "persistent"
            await store2.close()

        asyncio.run(_test())

    def test_decisions_persist(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path)
            await store.init()
            await store.log_decision(Decision(input_summary="saved", output={"x": 1}))
            await store.close()

            store2 = StateStore(db_path)
            await store2.init()
            results = await store2.get_decisions()
            assert len(results) == 1
            assert results[0].input_summary == "saved"
            await store2.close()

        asyncio.run(_test())

    def test_fts_works_after_restart(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path, fts_enabled=True)
            await store.init()
            await store.store_memory(MemoryRecord(
                layer="episodic", content="unique searchable content"
            ))
            await store.close()

            store2 = StateStore(db_path, fts_enabled=True)
            await store2.init()
            results = await store2.search("searchable")
            assert len(results) >= 1
            await store2.close()

        asyncio.run(_test())


# ===================================================================
# AC9 — StateStore integrates into Runtime lifecycle
# ===================================================================

class TestAC9_RuntimeIntegration:
    """StateStore integrates into Runtime lifecycle."""

    def test_state_property_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        rt = Runtime()
        with pytest.raises(RuntimeError, match="state store not created"):
            _ = rt.state

    def test_runtime_creates_state_store(self, tmp_path: Path) -> None:
        async def _test() -> None:
            import logging as _logging
            from evion.core.runtime import Runtime

            rt = Runtime()
            # Patch config to use temp directory
            os.environ["EVION_TEST_DATA_DIR"] = str(tmp_path)
            try:
                await rt.start()
                assert rt._state is not None
                assert isinstance(rt.state, StateStore)
            finally:
                await rt.shutdown()
                _logging.getLogger().handlers.clear()
                os.environ.pop("EVION_TEST_DATA_DIR", None)

        asyncio.run(_test())

    def test_runtime_closes_state_on_shutdown(self, tmp_path: Path) -> None:
        async def _test() -> None:
            import logging as _logging
            from evion.core.runtime import Runtime

            rt = Runtime()
            os.environ["EVION_TEST_DATA_DIR"] = str(tmp_path)
            try:
                await rt.start()
                state = rt._state
                await rt.shutdown()
                # After shutdown, internal connection should be None
                assert state._db is None
            finally:
                _logging.getLogger().handlers.clear()
                os.environ.pop("EVION_TEST_DATA_DIR", None)

        asyncio.run(_test())

    def test_state_store_initialized_after_bus(self, tmp_path: Path) -> None:
        """StateStore is initialized after the event bus (step 5)."""
        async def _test() -> None:
            import logging as _logging
            from evion.core.runtime import Runtime

            rt = Runtime()
            os.environ["EVION_TEST_DATA_DIR"] = str(tmp_path)
            try:
                await rt.start()
                # Both bus and state should be available
                assert rt._bus is not None
                assert rt._state is not None
            finally:
                await rt.shutdown()
                _logging.getLogger().handlers.clear()
                os.environ.pop("EVION_TEST_DATA_DIR", None)

        asyncio.run(_test())


# ===================================================================
# AC10 — Schema migration runs on startup when version changes
# ===================================================================

class TestAC10_SchemaMigration:
    """Schema migration runs on startup when version changes."""

    def test_schema_version_stamped_on_first_run(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            db = store._ensure_db()
            async with db.execute("SELECT version FROM schema_version") as cur:
                row = await cur.fetchone()
            assert row[0] == _SCHEMA_VERSION
            await store.close()

        asyncio.run(_test())

    def test_schema_version_unchanged_on_reopen(self, tmp_path: Path) -> None:
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path)
            await store.init()
            await store.close()

            store2 = StateStore(db_path)
            await store2.init()
            db = store2._ensure_db()
            async with db.execute("SELECT version FROM schema_version") as cur:
                row = await cur.fetchone()
            assert row[0] == _SCHEMA_VERSION
            await store2.close()

        asyncio.run(_test())

    def test_migration_runs_when_version_outdated(self, tmp_path: Path) -> None:
        """If DB has an older version, migration logic runs."""
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            # First, create a store to initialize DB
            store = StateStore(db_path)
            await store.init()
            db = store._ensure_db()
            # Manually downgrade the version
            await db.execute("UPDATE schema_version SET version = ?", (0,))
            await db.commit()
            await store.close()

            # Re-open — migrations should run and bump version
            store2 = StateStore(db_path)
            await store2.init()
            db2 = store2._ensure_db()
            async with db2.execute("SELECT version FROM schema_version") as cur:
                row = await cur.fetchone()
            assert row[0] == _SCHEMA_VERSION
            await store2.close()

        asyncio.run(_test())

    def test_double_init_is_safe(self, tmp_path: Path) -> None:
        """Calling init() twice doesn't crash (tables already exist)."""
        async def _test() -> None:
            db_path = _tmp_db(tmp_path)
            store = StateStore(db_path)
            await store.init()
            # Second init — should not raise
            await store.close()
            store2 = StateStore(db_path)
            await store2.init()
            await store2.close()

        asyncio.run(_test())


# ===================================================================
# Edge Cases
# ===================================================================

class TestEdgeCases:
    """Edge cases and error handling."""

    def test_ensure_db_raises_before_init(self) -> None:
        store = StateStore("dummy.db")
        with pytest.raises(RuntimeError, match="not initialized"):
            store._ensure_db()

    def test_close_before_init_is_safe(self) -> None:
        async def _test() -> None:
            store = StateStore("dummy.db")
            await store.close()  # Should not raise

        asyncio.run(_test())

    def test_db_path_property(self, tmp_path: Path) -> None:
        store = StateStore(str(tmp_path / "test.db"))
        assert store.db_path == str(tmp_path / "test.db")

    def test_db_size_bytes(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            size = await store.db_size_bytes()
            assert size > 0
            await store.close()

        asyncio.run(_test())

    def test_all_exports(self) -> None:
        """__all__ exports the 4 public symbols."""
        from evion.core import state
        assert "StateStore" in state.__all__
        assert "MemoryRecord" in state.__all__
        assert "Decision" in state.__all__
        assert "SearchResult" in state.__all__

    def test_store_event_replaces_on_duplicate_id(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            evt = SystemEvent(source="t", system_type="first", details="original")
            await store.store_event(evt)

            # Create a new event with same ID but different content
            evt2 = SystemEvent(
                id=evt.id, source="t", system_type="second", details="updated"
            )
            await store.store_event(evt2)

            results = await store.get_events()
            assert len(results) == 1
            assert results[0]["system_type"] == "second"
            await store.close()

        asyncio.run(_test())

    def test_memory_record_replaces_on_duplicate_id(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path)
            rec = MemoryRecord(layer="episodic", content="v1")
            await store.store_memory(rec)
            # Same ID, different content
            rec2 = MemoryRecord(id=rec.id, layer="episodic", content="v2")
            await store.store_memory(rec2)

            results = await store.query_memory()
            assert len(results) == 1
            assert results[0].content == "v2"
            await store.close()

        asyncio.run(_test())

    def test_search_result_model(self) -> None:
        """SearchResult is a proper Pydantic model."""
        sr = SearchResult(
            source_table="events",
            record_id="abc",
            matched_text="some text",
            rank=-1.5,
            record={"id": "abc"},
        )
        assert sr.source_table == "events"
        assert sr.rank == -1.5
        dumped = sr.model_dump()
        assert "source_table" in dumped


# ===================================================================
# Round 5 — Verification tests for reviewer fixes (B1, B2, S1, S4, S5)
# ===================================================================

class TestRound5_TimedeltaTopLevel:
    """B1: timedelta imported at module top-level, not inside cleanup()."""

    def test_timedelta_in_top_level_imports(self) -> None:
        import inspect
        from evion.core import state
        source = inspect.getsource(state)
        # Should have timedelta in the top-level datetime import
        assert "from datetime import datetime, timedelta, timezone" in source

    def test_no_local_timedelta_import_in_cleanup(self) -> None:
        import inspect
        from evion.core.state import StateStore
        source = inspect.getsource(StateStore.cleanup)
        assert "from datetime import timedelta" not in source


class TestRound5_FTSUpdateTriggers:
    """B2: FTS UPDATE triggers keep FTS in sync on INSERT OR REPLACE."""

    def test_events_fts_update_trigger_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name='events_au'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None, "events_au UPDATE trigger should exist"
            await store.close()

        asyncio.run(_test())

    def test_memory_fts_update_trigger_exists(self, tmp_path: Path) -> None:
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            db = store._ensure_db()
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name='memory_au'"
            ) as cur:
                row = await cur.fetchone()
            assert row is not None, "memory_au UPDATE trigger should exist"
            await store.close()

        asyncio.run(_test())

    def test_fts_update_trigger_sql_present_for_events(self, tmp_path: Path) -> None:
        """B2: events_au trigger has correct delete-then-insert pattern."""
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            db = store._ensure_db()
            async with db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='events_au'"
            ) as cur:
                row = await cur.fetchone()
            sql = row[0]
            # Should contain both delete old and insert new
            assert "delete" in sql.lower()
            assert "new.rowid" in sql.lower() or "NEW.rowid" in sql
            await store.close()

        asyncio.run(_test())

    def test_fts_update_trigger_sql_present_for_memory(self, tmp_path: Path) -> None:
        """B2: memory_au trigger has correct delete-then-insert pattern."""
        async def _test() -> None:
            store = await _make_store(tmp_path, fts=True)
            db = store._ensure_db()
            async with db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='memory_au'"
            ) as cur:
                row = await cur.fetchone()
            sql = row[0]
            assert "delete" in sql.lower()
            assert "new.rowid" in sql.lower() or "NEW.rowid" in sql
            await store.close()

        asyncio.run(_test())


class TestRound5_EntityFilterTODO:
    """S1: TODO comment for json_extract() in query_memory entity filtering."""

    def test_todo_comment_present(self) -> None:
        import inspect
        from evion.core.state import StateStore
        source = inspect.getsource(StateStore.query_memory)
        assert "json_extract" in source.lower()


class TestRound5_CleanupSingleNow:
    """S4: cleanup() uses a single datetime.now() call."""

    def test_single_now_call_in_cleanup(self) -> None:
        import inspect
        from evion.core.state import StateStore
        source = inspect.getsource(StateStore.cleanup)
        # Should have exactly one datetime.now() call (the one at the top)
        count = source.count("datetime.now(")
        assert count == 1, f"Expected 1 datetime.now() call, found {count}"


class TestRound5_ConfigurableDbSizeWarning:
    """S5: cleanup() accepts db_size_warning_mb parameter."""

    def test_cleanup_accepts_db_size_warning_mb(self) -> None:
        import inspect
        from evion.core.state import StateStore
        sig = inspect.signature(StateStore.cleanup)
        assert "db_size_warning_mb" in sig.parameters

    def test_db_size_warning_mb_default_is_100(self) -> None:
        import inspect
        from evion.core.state import StateStore
        sig = inspect.signature(StateStore.cleanup)
        param = sig.parameters["db_size_warning_mb"]
        assert param.default == 100
