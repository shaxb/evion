"""SQLite-backed persistent state store with FTS5 full-text search.

Provides storage for events, memory records, key-value component state,
and agent decisions. All data persists across restarts in ``data/evion.db``.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite
import structlog
from pydantic import BaseModel, Field

from evion.core.events import Event

__all__ = [
    "StateStore",
    "MemoryRecord",
    "Decision",
    "SearchResult",
]

logger = structlog.get_logger("evion.core.state")

# Current schema version — bump when adding migrations
_SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

def _new_id() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MemoryRecord(BaseModel):
    """A unified memory record (episodic / semantic / procedural)."""

    id: str = Field(default_factory=_new_id)
    layer: str = Field(description="Memory layer: episodic, semantic, procedural")
    source: str = Field(default="system", description="Origin channel/component")
    content: str = Field(description="Main text content")
    entities: dict[str, Any] = Field(default_factory=dict, description="Extracted entities")
    tags: list[str] = Field(default_factory=list, description="Classification tags")
    embedding: bytes | None = Field(default=None, description="Optional vector embedding")
    timestamp: datetime = Field(default_factory=_utcnow)
    expires_at: datetime | None = Field(default=None, description="Optional TTL")


class Decision(BaseModel):
    """A logged agent decision for auditing."""

    id: str = Field(default_factory=_new_id)
    event_id: str | None = Field(default=None, description="Triggering event ID")
    input_summary: str = Field(description="What was the input")
    output: dict[str, Any] = Field(default_factory=dict, description="What the agent decided")
    reasoning: str = Field(default="", description="Why (from LLM)")
    timestamp: datetime = Field(default_factory=_utcnow)


class SearchResult(BaseModel):
    """A single full-text search result."""

    source_table: str = Field(description="Table the match came from")
    record_id: str = Field(description="Primary key of the matched record")
    matched_text: str = Field(description="The text that matched")
    rank: float = Field(description="FTS5 relevance rank (lower = better)")
    record: dict[str, Any] = Field(default_factory=dict, description="Full original record")


# ---------------------------------------------------------------------------
# SQL Definitions
# ---------------------------------------------------------------------------

_CREATE_TABLES = """
-- Schema version tracking
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

-- Events table
CREATE TABLE IF NOT EXISTS events (
    id          TEXT PRIMARY KEY,
    event_type  TEXT NOT NULL,
    source      TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    priority    TEXT NOT NULL DEFAULT 'normal',
    payload     JSON NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE INDEX IF NOT EXISTS idx_events_source ON events(source);
CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events(timestamp);

-- Memory table (structure for F6, created here)
CREATE TABLE IF NOT EXISTS memory (
    id          TEXT PRIMARY KEY,
    layer       TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'system',
    content     TEXT NOT NULL,
    entities    JSON NOT NULL DEFAULT '{}',
    tags        JSON NOT NULL DEFAULT '[]',
    embedding   BLOB,
    timestamp   TEXT NOT NULL,
    expires_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_layer ON memory(layer);
CREATE INDEX IF NOT EXISTS idx_memory_source ON memory(source);
CREATE INDEX IF NOT EXISTS idx_memory_timestamp ON memory(timestamp);

-- Key-value store for component state
CREATE TABLE IF NOT EXISTS kv_store (
    namespace   TEXT NOT NULL,
    key         TEXT NOT NULL,
    value       JSON NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (namespace, key)
);

-- Decision log
CREATE TABLE IF NOT EXISTS decisions (
    id              TEXT PRIMARY KEY,
    event_id        TEXT,
    input_summary   TEXT NOT NULL,
    output          JSON NOT NULL DEFAULT '{}',
    reasoning       TEXT NOT NULL DEFAULT '',
    timestamp       TEXT NOT NULL
);
"""

_CREATE_FTS = """
-- FTS5 on events payload
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
    id UNINDEXED,
    event_type,
    source,
    payload,
    content=events,
    content_rowid=rowid,
    tokenize='unicode61'
);

-- FTS5 on memory content
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    id UNINDEXED,
    layer,
    source,
    content,
    content=memory,
    content_rowid=rowid,
    tokenize='unicode61'
);

-- Triggers to keep FTS in sync with events
CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
    INSERT INTO events_fts(rowid, id, event_type, source, payload)
    VALUES (new.rowid, new.id, new.event_type, new.source, new.payload);
END;
CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, id, event_type, source, payload)
    VALUES ('delete', old.rowid, old.id, old.event_type, old.source, old.payload);
END;
CREATE TRIGGER IF NOT EXISTS events_au AFTER UPDATE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, id, event_type, source, payload)
    VALUES ('delete', old.rowid, old.id, old.event_type, old.source, old.payload);
    INSERT INTO events_fts(rowid, id, event_type, source, payload)
    VALUES (new.rowid, new.id, new.event_type, new.source, new.payload);
END;

-- Triggers to keep FTS in sync with memory
CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory BEGIN
    INSERT INTO memory_fts(rowid, id, layer, source, content)
    VALUES (new.rowid, new.id, new.layer, new.source, new.content);
END;
CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, id, layer, source, content)
    VALUES ('delete', old.rowid, old.id, old.layer, old.source, old.content);
END;
CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory BEGIN
    INSERT INTO memory_fts(memory_fts, rowid, id, layer, source, content)
    VALUES ('delete', old.rowid, old.id, old.layer, old.source, old.content);
    INSERT INTO memory_fts(rowid, id, layer, source, content)
    VALUES (new.rowid, new.id, new.layer, new.source, new.content);
END;
"""


# ---------------------------------------------------------------------------
# StateStore
# ---------------------------------------------------------------------------

class StateStore:
    """Async SQLite state store with FTS5 full-text search.

    Usage::

        store = StateStore("data/evion.db", fts_enabled=True)
        await store.init()
        # ... use store ...
        await store.close()
    """

    def __init__(self, db_path: str = "data/evion.db", *, fts_enabled: bool = True) -> None:
        self._db_path = db_path
        self._fts_enabled = fts_enabled
        self._db: aiosqlite.Connection | None = None

    @property
    def db_path(self) -> str:
        return self._db_path

    # -- Lifecycle ------------------------------------------------------------

    async def init(self) -> None:
        """Open the database, create tables, and run pending migrations."""
        # Ensure parent directory exists
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._db = await aiosqlite.connect(self._db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA foreign_keys=ON")

        await self._create_schema()
        await self._run_migrations()

        db_size = Path(self._db_path).stat().st_size
        logger.info(
            "state_store_initialized",
            db_path=self._db_path,
            fts_enabled=self._fts_enabled,
            db_size_bytes=db_size,
        )

    async def close(self) -> None:
        """Close the database connection."""
        if self._db is not None:
            await self._db.close()
            self._db = None
            logger.info("state_store_closed")

    def _ensure_db(self) -> aiosqlite.Connection:
        """Return the active connection or raise."""
        if self._db is None:
            raise RuntimeError("StateStore not initialized — call init() first.")
        return self._db

    # -- Schema ---------------------------------------------------------------

    async def _create_schema(self) -> None:
        """Create all tables and FTS indexes."""
        db = self._ensure_db()
        await db.executescript(_CREATE_TABLES)
        if self._fts_enabled:
            await db.executescript(_CREATE_FTS)
        await db.commit()

    async def _run_migrations(self) -> None:
        """Run version-based schema migrations."""
        db = self._ensure_db()

        # Get current version
        async with db.execute("SELECT version FROM schema_version") as cursor:
            row = await cursor.fetchone()

        if row is None:
            # First run — stamp the version
            await db.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (_SCHEMA_VERSION,),
            )
            await db.commit()
            return

        current_version = row[0]
        if current_version < _SCHEMA_VERSION:
            # Run migrations in order
            for version in range(current_version + 1, _SCHEMA_VERSION + 1):
                migration_fn = getattr(self, f"_migrate_v{version}", None)
                if migration_fn is not None:
                    logger.info("running_migration", from_version=current_version, to_version=version)
                    await migration_fn(db)

            await db.execute(
                "UPDATE schema_version SET version = ?",
                (_SCHEMA_VERSION,),
            )
            await db.commit()

    # -- Events ---------------------------------------------------------------

    async def store_event(self, event: Event) -> None:
        """Persist an event to the database."""
        db = self._ensure_db()
        payload = json.dumps(event.model_dump(mode="json"))
        await db.execute(
            """INSERT OR REPLACE INTO events (id, event_type, source, timestamp, priority, payload)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                event.id,
                event.event_type,
                event.source,
                event.timestamp.isoformat(),
                event.priority.value,
                payload,
            ),
        )
        await db.commit()

    async def get_events(
        self,
        *,
        event_type: str | None = None,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Retrieve events with optional filtering.

        Returns dicts (deserialized payloads) rather than Event objects to
        avoid coupling to specific event subclass imports.
        """
        db = self._ensure_db()

        clauses: list[str] = []
        params: list[Any] = []

        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if since is not None:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())
        if until is not None:
            clauses.append("timestamp <= ?")
            params.append(until.isoformat())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"SELECT payload FROM events {where} ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()

        return [json.loads(row[0]) for row in rows]

    # -- Key-Value Store ------------------------------------------------------

    async def kv_set(self, namespace: str, key: str, value: Any) -> None:
        """Set a key-value pair in the given namespace."""
        db = self._ensure_db()
        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """INSERT OR REPLACE INTO kv_store (namespace, key, value, updated_at)
               VALUES (?, ?, ?, ?)""",
            (namespace, key, json.dumps(value), now),
        )
        await db.commit()

    async def kv_get(self, namespace: str, key: str) -> Any:
        """Get a value by namespace and key. Returns ``None`` if not found."""
        db = self._ensure_db()
        async with db.execute(
            "SELECT value FROM kv_store WHERE namespace = ? AND key = ?",
            (namespace, key),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return json.loads(row[0])

    async def kv_delete(self, namespace: str, key: str) -> None:
        """Delete a key from the given namespace."""
        db = self._ensure_db()
        await db.execute(
            "DELETE FROM kv_store WHERE namespace = ? AND key = ?",
            (namespace, key),
        )
        await db.commit()

    async def kv_list(self, namespace: str) -> dict[str, Any]:
        """List all key-value pairs in a namespace."""
        db = self._ensure_db()
        async with db.execute(
            "SELECT key, value FROM kv_store WHERE namespace = ?",
            (namespace,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {row[0]: json.loads(row[1]) for row in rows}

    # -- Memory ---------------------------------------------------------------

    async def store_memory(self, record: MemoryRecord) -> None:
        """Persist a new memory record (insert only)."""
        db = self._ensure_db()
        await db.execute(
            """INSERT OR REPLACE INTO memory
               (id, layer, source, content, entities, tags, embedding, timestamp, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.id,
                record.layer,
                record.source,
                record.content,
                json.dumps(record.entities),
                json.dumps(record.tags),
                record.embedding,
                record.timestamp.isoformat(),
                record.expires_at.isoformat() if record.expires_at else None,
            ),
        )
        await db.commit()

    async def update_memory(self, record: MemoryRecord) -> None:
        """Update an existing memory record in-place.

        Uses ``UPDATE`` instead of ``INSERT OR REPLACE`` to preserve the
        SQLite ``rowid``, which keeps FTS5 content-sync triggers working
        correctly.
        """
        db = self._ensure_db()
        await db.execute(
            """UPDATE memory
               SET layer = ?, source = ?, content = ?, entities = ?,
                   tags = ?, embedding = ?, timestamp = ?, expires_at = ?
               WHERE id = ?""",
            (
                record.layer,
                record.source,
                record.content,
                json.dumps(record.entities),
                json.dumps(record.tags),
                record.embedding,
                record.timestamp.isoformat(),
                record.expires_at.isoformat() if record.expires_at else None,
                record.id,
            ),
        )
        await db.commit()

    async def count_memory(self, layer: str | None = None) -> int:
        """Return the number of memory records, optionally filtered by layer."""
        db = self._ensure_db()
        if layer is not None:
            async with db.execute(
                "SELECT COUNT(*) FROM memory WHERE layer = ?", (layer,)
            ) as cursor:
                row = await cursor.fetchone()
        else:
            async with db.execute("SELECT COUNT(*) FROM memory") as cursor:
                row = await cursor.fetchone()
        return row[0] if row else 0

    async def query_memory(
        self,
        *,
        layer: str | None = None,
        source: str | None = None,
        since: datetime | None = None,
        entities: dict[str, Any] | None = None,
        limit: int = 50,
    ) -> list[MemoryRecord]:
        """Retrieve memory records with optional filtering."""
        db = self._ensure_db()

        clauses: list[str] = []
        params: list[Any] = []

        if layer is not None:
            clauses.append("layer = ?")
            params.append(layer)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if since is not None:
            clauses.append("timestamp >= ?")
            params.append(since.isoformat())

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = f"""SELECT id, layer, source, content, entities, tags, embedding,
                           timestamp, expires_at
                    FROM memory {where} ORDER BY timestamp DESC LIMIT ?"""
        params.append(limit)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()

        results = []
        for row in rows:
            record = MemoryRecord(
                id=row[0],
                layer=row[1],
                source=row[2],
                content=row[3],
                entities=json.loads(row[4]),
                tags=json.loads(row[5]),
                embedding=row[6],
                timestamp=datetime.fromisoformat(row[7]),
                expires_at=datetime.fromisoformat(row[8]) if row[8] else None,
            )
            # Post-filter by entities if requested
            # TODO: use json_extract() for server-side filtering at scale
            if entities is not None:
                if not all(
                    record.entities.get(k) == v for k, v in entities.items()
                ):
                    continue
            results.append(record)

        return results

    # -- Decisions ------------------------------------------------------------

    async def log_decision(self, decision: Decision) -> None:
        """Persist an agent decision."""
        db = self._ensure_db()
        await db.execute(
            """INSERT OR REPLACE INTO decisions
               (id, event_id, input_summary, output, reasoning, timestamp)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                decision.id,
                decision.event_id,
                decision.input_summary,
                json.dumps(decision.output),
                decision.reasoning,
                decision.timestamp.isoformat(),
            ),
        )
        await db.commit()

    async def get_decisions(
        self,
        *,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[Decision]:
        """Retrieve logged decisions."""
        db = self._ensure_db()

        if since is not None:
            query = """SELECT id, event_id, input_summary, output, reasoning, timestamp
                       FROM decisions WHERE timestamp >= ?
                       ORDER BY timestamp DESC LIMIT ?"""
            params: tuple = (since.isoformat(), limit)
        else:
            query = """SELECT id, event_id, input_summary, output, reasoning, timestamp
                       FROM decisions ORDER BY timestamp DESC LIMIT ?"""
            params = (limit,)

        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()

        return [
            Decision(
                id=row[0],
                event_id=row[1],
                input_summary=row[2],
                output=json.loads(row[3]),
                reasoning=row[4],
                timestamp=datetime.fromisoformat(row[5]),
            )
            for row in rows
        ]

    # -- Full-Text Search -----------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        tables: list[str] | None = None,
        limit: int = 20,
    ) -> list[SearchResult]:
        """Full-text search across events and memory using FTS5.

        Args:
            query: Natural language or FTS5 query string.
            tables: Restrict to specific tables (``["events", "memory"]``).
                    Defaults to both.
            limit: Maximum results to return.

        Returns:
            List of ``SearchResult`` ordered by relevance (best first).
        """
        if not self._fts_enabled:
            logger.warning("fts_search_disabled")
            return []

        db = self._ensure_db()
        search_tables = tables or ["events", "memory"]
        results: list[SearchResult] = []

        # Escape query for FTS5 — wrap each token in quotes for safety
        safe_query = " ".join(f'"{token}"' for token in query.split())

        if "events" in search_tables:
            try:
                async with db.execute(
                    """SELECT e.id, e.event_type, e.source, e.payload, e.timestamp,
                              rank
                       FROM events_fts
                       JOIN events e ON events_fts.id = e.id
                       WHERE events_fts MATCH ?
                       ORDER BY rank
                       LIMIT ?""",
                    (safe_query, limit),
                ) as cursor:
                    async for row in cursor:
                        results.append(SearchResult(
                            source_table="events",
                            record_id=row[0],
                            matched_text=row[3][:200],  # Truncate payload preview
                            rank=row[5],
                            record={
                                "id": row[0],
                                "event_type": row[1],
                                "source": row[2],
                                "payload": json.loads(row[3]),
                                "timestamp": row[4],
                            },
                        ))
            except aiosqlite.OperationalError as exc:
                logger.warning("fts_search_error", table="events", error=str(exc))

        if "memory" in search_tables:
            try:
                async with db.execute(
                    """SELECT m.id, m.layer, m.source, m.content, m.entities, m.tags,
                              m.timestamp, rank
                       FROM memory_fts
                       JOIN memory m ON memory_fts.id = m.id
                       WHERE memory_fts MATCH ?
                       ORDER BY rank
                       LIMIT ?""",
                    (safe_query, limit),
                ) as cursor:
                    async for row in cursor:
                        results.append(SearchResult(
                            source_table="memory",
                            record_id=row[0],
                            matched_text=row[3][:200],
                            rank=row[7],
                            record={
                                "id": row[0],
                                "layer": row[1],
                                "source": row[2],
                                "content": row[3],
                                "entities": json.loads(row[4]),
                                "tags": json.loads(row[5]),
                                "timestamp": row[6],
                            },
                        ))
            except aiosqlite.OperationalError as exc:
                logger.warning("fts_search_error", table="memory", error=str(exc))

        # Sort combined results by rank (lower = more relevant in FTS5)
        results.sort(key=lambda r: r.rank)
        return results[:limit]

    # -- Maintenance ----------------------------------------------------------

    async def cleanup(
        self,
        *,
        event_retention_days: int = 30,
        memory_retention_days: int = 90,
        db_size_warning_mb: int = 100,
    ) -> dict[str, int]:
        """Delete expired records.

        Returns a dict with counts of deleted rows per table.
        """
        db = self._ensure_db()
        deleted: dict[str, int] = {}
        now = datetime.now(timezone.utc)

        # Events older than retention period
        cutoff_events = (now - timedelta(days=event_retention_days)).isoformat()
        cursor = await db.execute(
            "DELETE FROM events WHERE timestamp < ?", (cutoff_events,)
        )
        deleted["events"] = cursor.rowcount

        # Memory records that have expired
        now_iso = now.isoformat()
        cursor = await db.execute(
            "DELETE FROM memory WHERE expires_at IS NOT NULL AND expires_at < ?",
            (now_iso,),
        )
        deleted["memory_expired"] = cursor.rowcount

        # Memory records older than retention period
        cutoff_memory = (now - timedelta(days=memory_retention_days)).isoformat()
        cursor = await db.execute(
            "DELETE FROM memory WHERE timestamp < ?", (cutoff_memory,)
        )
        deleted["memory_old"] = cursor.rowcount

        await db.commit()

        # Log database size
        db_size = Path(self._db_path).stat().st_size
        logger.info(
            "state_store_cleanup",
            deleted=deleted,
            db_size_bytes=db_size,
        )
        if db_size > db_size_warning_mb * 1024 * 1024:
            logger.warning(
                "state_store_large_db",
                db_size_bytes=db_size,
                db_size_mb=round(db_size / (1024 * 1024), 1),
            )

        return deleted

    async def db_size_bytes(self) -> int:
        """Return current database file size in bytes."""
        return Path(self._db_path).stat().st_size
