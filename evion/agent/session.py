"""ADK session management for Evion.

Wraps ``InMemorySessionService`` from the ADK.  One session per
conversation thread (CLI = one session, future Telegram = per-chat).
Sessions are in-memory — lost on restart (persistent service can be
built later using the state store).
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from google.adk.sessions import InMemorySessionService, Session

__all__ = ["SessionManager"]

logger = structlog.get_logger("evion.agent.session")

_APP_NAME = "evion"


class SessionManager:
    """Thin wrapper around ADK's ``InMemorySessionService``.

    Provides a simpler API for the ``EvionAgent``:
    - ``get_or_create(user_id, thread_id)`` — idempotent session access.
    - ``reset(user_id, thread_id)`` — destroy and recreate a session.
    - ``close()`` — cleanup.

    Usage::

        sm = SessionManager()
        session = await sm.get_or_create("cli_user")
    """

    def __init__(self, *, app_name: str = _APP_NAME) -> None:
        self._app_name = app_name
        self._service = InMemorySessionService()
        # Track session IDs:  (user_id, thread_id) → session_id
        self._sessions: dict[tuple[str, str], str] = {}

    @property
    def service(self) -> InMemorySessionService:
        """Return the underlying ADK session service (needed by Runner)."""
        return self._service

    @property
    def app_name(self) -> str:
        """Return the application name used for session scoping."""
        return self._app_name

    async def get_or_create(
        self,
        user_id: str = "default",
        thread_id: str = "main",
        *,
        state: dict[str, Any] | None = None,
    ) -> Session:
        """Return an existing session or create a new one.

        Args:
            user_id: User identifier (e.g. ``"cli_user"``).
            thread_id: Conversation thread (e.g. ``"main"``).
            state: Optional initial state for a new session.

        Returns:
            An ADK ``Session`` instance.
        """
        key = (user_id, thread_id)

        if key in self._sessions:
            session_id = self._sessions[key]
            session = await self._service.get_session(
                app_name=self._app_name,
                user_id=user_id,
                session_id=session_id,
            )
            if session is not None:
                return session
            # Session was deleted externally — fall through to create
            del self._sessions[key]

        session_id = str(uuid.uuid4())
        session = await self._service.create_session(
            app_name=self._app_name,
            user_id=user_id,
            session_id=session_id,
            state=state,
        )
        self._sessions[key] = session_id
        logger.info(
            "session_created",
            user_id=user_id,
            thread_id=thread_id,
            session_id=session_id,
        )
        return session

    async def reset(
        self,
        user_id: str = "default",
        thread_id: str = "main",
    ) -> Session:
        """Delete the current session and create a fresh one.

        Args:
            user_id: User identifier.
            thread_id: Conversation thread.

        Returns:
            A new ``Session``.
        """
        key = (user_id, thread_id)

        if key in self._sessions:
            old_id = self._sessions.pop(key)
            try:
                await self._service.delete_session(
                    app_name=self._app_name,
                    user_id=user_id,
                    session_id=old_id,
                )
            except Exception:
                logger.debug("session_delete_failed", session_id=old_id, exc_info=True)

        return await self.get_or_create(user_id, thread_id)

    async def list_sessions(self, user_id: str = "default") -> list[Session]:
        """List all sessions for a user.

        Returns:
            List of ``Session`` objects.
        """
        result = await self._service.list_sessions(
            app_name=self._app_name,
            user_id=user_id,
        )
        # The SDK may return a ListSessionsResponse or a list
        if hasattr(result, "sessions"):
            return list(result.sessions)
        if isinstance(result, list):
            return result
        return []

    async def close(self) -> None:
        """Clean up all sessions."""
        self._sessions.clear()
        logger.info("session_manager_closed")
