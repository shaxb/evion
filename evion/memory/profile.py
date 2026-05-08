"""User profile & personalization — a living model of who you are.

Stores structured information about the user: identity, preferences,
known people, daily routines, communication style, corrections, and
arbitrary custom data.  The profile is persisted in the state store's
KV namespace ``"user_profile"`` and is injected into the agent's system
prompt before every task.

Unlike raw semantic memory, the profile is a *curated* view of facts
that are specifically about the user, kept compact for prompt injection
(target: ~500 tokens).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import structlog
from pydantic import BaseModel, Field

from evion.core.state import StateStore

__all__ = [
    "UserProfile",
    "Person",
    "Routine",
    "Correction",
    "ProfileManager",
]

logger = structlog.get_logger("evion.memory.profile")

# KV namespace for profile storage
_KV_NAMESPACE = "user_profile"
_KV_KEY = "profile_data"

# Max prompt budget for profile context (tokens, chars/4 heuristic)
_MAX_PROFILE_TOKENS = 500


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Person(BaseModel):
    """A known person in the user's life."""

    name: str = Field(description="Person's name")
    relationship: str = Field(
        default="", description="Relationship to user (mom, boss, friend, …)"
    )
    contact_channels: list[str] = Field(
        default_factory=list,
        description="Where this person can be reached (telegram, email, …)",
    )
    notes: str = Field(default="", description="Any extra notes about this person")


class Routine(BaseModel):
    """A recurring daily/weekly pattern."""

    description: str = Field(description="What the routine is")
    schedule: str = Field(
        default="", description="When it happens (e.g. 'daily at 10 AM')"
    )
    source: str = Field(
        default="observed",
        description="How learned: 'explicit' (user told us) or 'observed'",
    )


class Correction(BaseModel):
    """A user correction — records what went wrong and the fix."""

    original_behavior: str = Field(description="What the agent did wrong")
    correction: str = Field(description="What the user wanted instead")
    timestamp: datetime = Field(default_factory=_utcnow)


class UserProfile(BaseModel):
    """Living user profile — updated incrementally over time.

    Stored as a single JSON blob in the state store KV namespace.
    """

    # --- Identity (explicitly set) ---
    name: str = Field(default="", description="User's name")
    timezone: str = Field(default="", description="User's timezone (e.g. 'UTC+5')")
    language: str = Field(default="", description="Preferred language")
    location: str = Field(default="", description="General location")

    # --- Preferences ---
    response_style: str = Field(
        default="",
        description="Preferred response style: concise, verbose, balanced",
    )
    notification_preferences: dict[str, str] = Field(
        default_factory=dict,
        description="Channel → priority mapping for notifications",
    )
    topics_of_interest: list[str] = Field(
        default_factory=list,
        description="Topics the user cares about",
    )

    # --- People ---
    people: list[Person] = Field(
        default_factory=list,
        description="Known people and relationships",
    )

    # --- Routines ---
    routines: list[Routine] = Field(
        default_factory=list,
        description="Recurring patterns and habits",
    )

    # --- Communication style ---
    communication_style: str = Field(
        default="",
        description="How the user communicates: formal, casual, …",
    )

    # --- Corrections ---
    corrections: list[Correction] = Field(
        default_factory=list,
        description="Things the user corrected",
    )

    # --- Custom data ---
    custom: dict[str, Any] = Field(
        default_factory=dict,
        description="Open-ended key-value pairs for anything else",
    )

    # -- Profile output -------------------------------------------------------

    def to_prompt_context(self) -> str:
        """Format the profile into natural text for the agent's system prompt.

        Stays within ~500 tokens by prioritizing identity, recent
        corrections, and communication style.  Returns ``""`` if profile
        is essentially empty.
        """
        lines: list[str] = []

        # Identity
        identity_parts: list[str] = []
        if self.name:
            identity_parts.append(f"Name: {self.name}")
        if self.timezone:
            identity_parts.append(f"Timezone: {self.timezone}")
        if self.language:
            identity_parts.append(f"Language: {self.language}")
        if self.location:
            identity_parts.append(f"Location: {self.location}")
        if identity_parts:
            lines.append("- " + ", ".join(identity_parts))

        # Communication style / response preference
        style_parts: list[str] = []
        if self.communication_style:
            style_parts.append(f"Communication: {self.communication_style}")
        if self.response_style:
            style_parts.append(f"Response style: {self.response_style}")
        if style_parts:
            lines.append("- " + ", ".join(style_parts))

        # Notification preferences (excluded from prompt for token budget)
        # notification_preferences are stored but not rendered here;
        # they are used by the notification subsystem directly.

        # Topics of interest
        if self.topics_of_interest:
            lines.append(f"- Interests: {', '.join(self.topics_of_interest[:5])}")

        # People
        for person in self.people[:5]:
            parts = [person.name]
            if person.relationship:
                parts.append(f"({person.relationship})")
            if person.contact_channels:
                parts.append(f"[{', '.join(person.contact_channels)}]")
            lines.append(f"- Person: {' '.join(parts)}")

        # Routines
        for routine in self.routines[:3]:
            sched = f" — {routine.schedule}" if routine.schedule else ""
            lines.append(f"- Routine: {routine.description}{sched}")

        # Corrections (most recent first, max 3)
        recent_corrections = sorted(
            self.corrections, key=lambda c: c.timestamp, reverse=True
        )[:3]
        for corr in recent_corrections:
            lines.append(
                f"- Correction: Don't {corr.original_behavior}. "
                f"Instead: {corr.correction}"
            )

        # Custom entries (top 3)
        for key, value in list(self.custom.items())[:3]:
            lines.append(f"- {key}: {value}")

        if not lines:
            return ""

        # Truncate to budget
        result = "\n".join(lines)
        max_chars = _MAX_PROFILE_TOKENS * 4  # chars/4 heuristic
        if len(result) > max_chars:
            result = result[:max_chars - 3] + "..."

        return result

    @property
    def is_empty(self) -> bool:
        """True if the profile has no meaningful data."""
        return not any([
            self.name,
            self.timezone,
            self.language,
            self.location,
            self.response_style,
            self.communication_style,
            self.topics_of_interest,
            self.people,
            self.routines,
            self.corrections,
            self.custom,
            self.notification_preferences,
        ])

    # -- Mutation helpers (incremental updates) --------------------------------

    def set_identity(
        self,
        *,
        name: str | None = None,
        timezone: str | None = None,
        language: str | None = None,
        location: str | None = None,
    ) -> None:
        """Update identity fields (only non-None values are changed)."""
        if name is not None:
            self.name = name
        if timezone is not None:
            self.timezone = timezone
        if language is not None:
            self.language = language
        if location is not None:
            self.location = location

    def set_preference(self, key: str, value: str) -> None:
        """Set a preference by key name.

        Supported keys: ``response_style``, ``communication_style``.
        Other keys go to ``custom``.
        """
        if key == "response_style":
            self.response_style = value
        elif key == "communication_style":
            self.communication_style = value
        else:
            self.custom[key] = value

    def add_person(self, person: Person) -> None:
        """Add or update a person in the people list.

        If a person with the same name (case-insensitive) exists, they
        are replaced.
        """
        self.people = [
            p for p in self.people if p.name.lower() != person.name.lower()
        ]
        self.people.append(person)

    def remove_person(self, name: str) -> bool:
        """Remove a person by name. Returns True if removed."""
        orig_len = len(self.people)
        self.people = [
            p for p in self.people if p.name.lower() != name.lower()
        ]
        return len(self.people) < orig_len

    def add_routine(self, routine: Routine) -> None:
        """Add a routine.  Replaces existing with same description (case-insensitive)."""
        self.routines = [
            r for r in self.routines
            if r.description.lower() != routine.description.lower()
        ]
        self.routines.append(routine)

    def remove_routine(self, description: str) -> bool:
        """Remove a routine by description. Returns True if removed."""
        orig_len = len(self.routines)
        self.routines = [
            r for r in self.routines
            if r.description.lower() != description.lower()
        ]
        return len(self.routines) < orig_len

    def add_correction(self, original_behavior: str, correction: str) -> None:
        """Record a user correction."""
        self.corrections.append(
            Correction(
                original_behavior=original_behavior,
                correction=correction,
            )
        )
        # Keep last 10 corrections max (chronologically appended, trim oldest)
        if len(self.corrections) > 10:
            self.corrections = self.corrections[-10:]

    def add_topic(self, topic: str) -> None:
        """Add a topic of interest (deduped, case-insensitive)."""
        if topic.lower() not in {t.lower() for t in self.topics_of_interest}:
            self.topics_of_interest.append(topic)

    def remove_topic(self, topic: str) -> bool:
        """Remove a topic of interest. Returns True if removed."""
        orig_len = len(self.topics_of_interest)
        self.topics_of_interest = [
            t for t in self.topics_of_interest
            if t.lower() != topic.lower()
        ]
        return len(self.topics_of_interest) < orig_len

    def export_json(self) -> str:
        """Export the full profile as a JSON string."""
        return self.model_dump_json(indent=2)

    def reset(self) -> None:
        """Reset the profile to empty defaults."""
        empty = UserProfile()
        for field_name in UserProfile.model_fields:
            setattr(self, field_name, getattr(empty, field_name))


# ---------------------------------------------------------------------------
# ProfileManager — persistence layer
# ---------------------------------------------------------------------------

class ProfileManager:
    """Manages loading, saving, and updating the user profile.

    Persists the profile in the state store's KV namespace.

    Usage::

        mgr = ProfileManager(state_store)
        await mgr.load()
        mgr.profile.set_identity(name="Ahmed", timezone="UTC+5")
        await mgr.save()
    """

    def __init__(self, state_store: StateStore) -> None:
        self._store = state_store
        self._profile = UserProfile()

    @property
    def profile(self) -> UserProfile:
        """Return the current user profile."""
        return self._profile

    async def load(self) -> UserProfile:
        """Load the profile from the state store.

        If no profile exists yet, returns the default empty profile.

        Returns:
            The loaded :class:`UserProfile`.
        """
        data = await self._store.kv_get(_KV_NAMESPACE, _KV_KEY)
        if data is not None:
            try:
                self._profile = UserProfile.model_validate(data)
                logger.info("profile_loaded", name=self._profile.name or "(unnamed)")
            except Exception:
                logger.warning("profile_load_failed", exc_info=True)
                self._profile = UserProfile()
        else:
            logger.info("profile_not_found", msg="Starting with empty profile")
            self._profile = UserProfile()
        return self._profile

    async def save(self) -> None:
        """Persist the current profile to the state store."""
        await self._store.kv_set(
            _KV_NAMESPACE,
            _KV_KEY,
            self._profile.model_dump(mode="json"),
        )
        logger.debug("profile_saved", name=self._profile.name or "(unnamed)")

    async def update_and_save(self, **kwargs: Any) -> None:
        """Update specific profile fields and save.

        Accepts any combination of ``set_identity`` kwargs or direct
        field assignments.

        Args:
            **kwargs: Field names and values to update.
        """
        # Identity fields
        identity_keys = {"name", "timezone", "language", "location"}
        identity_updates = {k: v for k, v in kwargs.items() if k in identity_keys}
        if identity_updates:
            self._profile.set_identity(**identity_updates)

        # Direct field assignments for other known fields
        _allowed_fields = set(UserProfile.model_fields) - identity_keys
        for key, value in kwargs.items():
            if key in identity_keys:
                continue
            if key == "response_style":
                self._profile.response_style = value
            elif key == "communication_style":
                self._profile.communication_style = value
            elif key == "topics_of_interest" and isinstance(value, list):
                self._profile.topics_of_interest = value
            elif key in _allowed_fields:
                setattr(self._profile, key, value)
            # Unknown keys are silently ignored for safety

        # Re-validate after mutations to catch type errors early
        self._profile = UserProfile.model_validate(
            self._profile.model_dump(mode="json")
        )

        await self.save()

    async def reset_and_save(self) -> None:
        """Reset the profile to defaults and save."""
        self._profile.reset()
        await self.save()
        logger.info("profile_reset")

    async def delete(self) -> None:
        """Delete the profile from the state store entirely."""
        await self._store.kv_delete(_KV_NAMESPACE, _KV_KEY)
        self._profile = UserProfile()
        logger.info("profile_deleted")
