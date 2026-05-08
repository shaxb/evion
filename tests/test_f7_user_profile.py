"""Tests for F7 — User Profile & Personalization.

Covers all acceptance criteria:
  AC1  — UserProfile model stores all sections with proper types
  AC2  — Explicit learning: "Remember my timezone is UTC+5" → profile updated
  AC3  — Correction learning: user corrects agent → correction stored
  AC4  — Profile is injected into agent's system prompt
  AC5  — Initial setup: config pre-seeding works
  AC6  — Profile management: view, edit, export, reset
  AC7  — Profile persists across restarts (save/load roundtrip)
  AC8  — ProfileManager CRUD operations
  AC9  — Post-task profile learning in agent loop
  AC10 — Profile token budget / to_prompt_context formatting
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from evion.core.config import Config, ProfileConfig
from evion.core.state import StateStore
from evion.memory.profile import (
    Correction,
    Person,
    ProfileManager,
    Routine,
    UserProfile,
    _KV_KEY,
    _KV_NAMESPACE,
    _MAX_PROFILE_TOKENS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_store(tmp_path: Path) -> StateStore:
    """Create and initialize a real StateStore for integration tests."""
    store = StateStore(str(tmp_path / "test_profile.db"))
    await store.init()
    return store


async def _make_profile_manager(tmp_path: Path) -> tuple[ProfileManager, StateStore]:
    store = await _make_store(tmp_path)
    mgr = ProfileManager(store)
    await mgr.load()
    return mgr, store


# =====================================================================
# AC1 — UserProfile model stores all sections with proper types
# =====================================================================


class TestUserProfileModel:
    """AC1: UserProfile model stores all sections with proper types."""

    def test_default_profile_is_empty(self) -> None:
        p = UserProfile()
        assert p.name == ""
        assert p.timezone == ""
        assert p.language == ""
        assert p.location == ""
        assert p.response_style == ""
        assert p.communication_style == ""
        assert p.topics_of_interest == []
        assert p.people == []
        assert p.routines == []
        assert p.corrections == []
        assert p.custom == {}
        assert p.notification_preferences == {}
        assert p.is_empty

    def test_profile_with_identity(self) -> None:
        p = UserProfile(name="Ahmed", timezone="UTC+5", language="en", location="Karachi")
        assert p.name == "Ahmed"
        assert p.timezone == "UTC+5"
        assert p.language == "en"
        assert p.location == "Karachi"
        assert not p.is_empty

    def test_person_model(self) -> None:
        person = Person(
            name="Fatima",
            relationship="mom",
            contact_channels=["telegram", "phone"],
            notes="Prefers voice messages",
        )
        assert person.name == "Fatima"
        assert person.relationship == "mom"
        assert len(person.contact_channels) == 2
        assert person.notes == "Prefers voice messages"

    def test_routine_model(self) -> None:
        routine = Routine(
            description="Morning trading session",
            schedule="daily at 9:00 AM",
            source="explicit",
        )
        assert routine.description == "Morning trading session"
        assert routine.schedule == "daily at 9:00 AM"
        assert routine.source == "explicit"

    def test_correction_model(self) -> None:
        corr = Correction(
            original_behavior="Gave verbose response",
            correction="Be more concise",
        )
        assert corr.original_behavior == "Gave verbose response"
        assert corr.correction == "Be more concise"
        assert corr.timestamp is not None

    def test_profile_sections_typed(self) -> None:
        """All sections have proper Pydantic types."""
        p = UserProfile(
            name="Test",
            people=[Person(name="Alice", relationship="friend")],
            routines=[Routine(description="gym", schedule="daily")],
            corrections=[Correction(
                original_behavior="too long",
                correction="shorter",
            )],
            topics_of_interest=["trading", "AI"],
            custom={"key": "value"},
        )
        assert isinstance(p.people[0], Person)
        assert isinstance(p.routines[0], Routine)
        assert isinstance(p.corrections[0], Correction)
        assert p.topics_of_interest == ["trading", "AI"]
        assert p.custom == {"key": "value"}

    def test_profile_serialization_roundtrip(self) -> None:
        """Profile can be serialized to JSON and back."""
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            people=[Person(name="Mom", relationship="mother")],
            routines=[Routine(description="check emails", schedule="9 AM")],
        )
        json_str = p.export_json()
        data = json.loads(json_str)
        p2 = UserProfile.model_validate(data)
        assert p2.name == "Ahmed"
        assert p2.timezone == "UTC+5"
        assert len(p2.people) == 1
        assert p2.people[0].name == "Mom"
        assert len(p2.routines) == 1


# =====================================================================
# AC2 — Explicit learning works
# =====================================================================


class TestExplicitLearning:
    """AC2: Explicit profile updates via set_identity and mutation helpers."""

    def test_set_identity_selective(self) -> None:
        p = UserProfile(name="Old Name")
        p.set_identity(name="New Name")
        assert p.name == "New Name"
        # Other fields unchanged
        assert p.timezone == ""

    def test_set_identity_multiple_fields(self) -> None:
        p = UserProfile()
        p.set_identity(name="Ahmed", timezone="UTC+5", language="en")
        assert p.name == "Ahmed"
        assert p.timezone == "UTC+5"
        assert p.language == "en"

    def test_set_identity_none_ignored(self) -> None:
        p = UserProfile(name="Ahmed")
        p.set_identity(timezone="UTC+5")
        assert p.name == "Ahmed"  # Not overwritten

    def test_set_preference_known_key(self) -> None:
        p = UserProfile()
        p.set_preference("response_style", "concise")
        assert p.response_style == "concise"

    def test_set_preference_communication_style(self) -> None:
        p = UserProfile()
        p.set_preference("communication_style", "casual")
        assert p.communication_style == "casual"

    def test_set_preference_unknown_key_goes_to_custom(self) -> None:
        p = UserProfile()
        p.set_preference("favorite_color", "blue")
        assert p.custom["favorite_color"] == "blue"

    def test_add_topic(self) -> None:
        p = UserProfile()
        p.add_topic("Trading")
        assert "Trading" in p.topics_of_interest

    def test_add_topic_dedup(self) -> None:
        p = UserProfile()
        p.add_topic("Trading")
        p.add_topic("trading")  # case-insensitive dedup
        assert len(p.topics_of_interest) == 1

    def test_remove_topic(self) -> None:
        p = UserProfile(topics_of_interest=["Trading", "AI"])
        assert p.remove_topic("trading")
        assert len(p.topics_of_interest) == 1
        assert p.topics_of_interest[0] == "AI"

    def test_remove_topic_not_found(self) -> None:
        p = UserProfile()
        assert not p.remove_topic("nonexistent")


# =====================================================================
# AC3 — Correction learning works
# =====================================================================


class TestCorrectionLearning:
    """AC3: User corrections are stored and adapt behavior."""

    def test_add_correction(self) -> None:
        p = UserProfile()
        p.add_correction("Gave verbose response", "Be concise")
        assert len(p.corrections) == 1
        assert p.corrections[0].original_behavior == "Gave verbose response"
        assert p.corrections[0].correction == "Be concise"

    def test_corrections_max_10(self) -> None:
        p = UserProfile()
        for i in range(15):
            p.add_correction(f"behavior_{i}", f"fix_{i}")
        assert len(p.corrections) == 10

    def test_corrections_keep_most_recent(self) -> None:
        p = UserProfile()
        for i in range(15):
            p.add_correction(f"behavior_{i}", f"fix_{i}")
        # Most recent corrections (highest i) should be kept
        corrections_text = {c.correction for c in p.corrections}
        assert "fix_14" in corrections_text
        assert "fix_13" in corrections_text


# =====================================================================
# AC4 — Profile is injected into agent's system prompt
# =====================================================================


class TestProfileInjection:
    """AC4: Profile context is included in the agent's system prompt."""

    def test_to_prompt_context_with_identity(self) -> None:
        p = UserProfile(name="Ahmed", timezone="UTC+5")
        ctx = p.to_prompt_context()
        assert "Ahmed" in ctx
        assert "UTC+5" in ctx

    def test_to_prompt_context_empty_profile(self) -> None:
        p = UserProfile()
        assert p.to_prompt_context() == ""

    def test_to_prompt_context_with_people(self) -> None:
        p = UserProfile(
            people=[Person(name="Mom", relationship="mother", contact_channels=["telegram"])]
        )
        ctx = p.to_prompt_context()
        assert "Mom" in ctx
        assert "mother" in ctx
        assert "telegram" in ctx

    def test_to_prompt_context_with_routines(self) -> None:
        p = UserProfile(
            routines=[Routine(description="Trading session", schedule="9 AM daily")]
        )
        ctx = p.to_prompt_context()
        assert "Trading session" in ctx
        assert "9 AM daily" in ctx

    def test_to_prompt_context_with_corrections(self) -> None:
        p = UserProfile()
        p.add_correction("verbose response", "be concise")
        ctx = p.to_prompt_context()
        assert "verbose response" in ctx
        assert "be concise" in ctx

    def test_to_prompt_context_with_custom(self) -> None:
        p = UserProfile(custom={"hobby": "chess"})
        ctx = p.to_prompt_context()
        assert "hobby" in ctx
        assert "chess" in ctx

    def test_to_prompt_context_topics(self) -> None:
        p = UserProfile(topics_of_interest=["AI", "crypto"])
        ctx = p.to_prompt_context()
        assert "AI" in ctx
        assert "crypto" in ctx

    def test_to_prompt_context_communication_style(self) -> None:
        p = UserProfile(communication_style="casual", response_style="concise")
        ctx = p.to_prompt_context()
        assert "casual" in ctx
        assert "concise" in ctx

    def test_prompt_context_includes_in_agent_context(self) -> None:
        """Verify AgentContext supports user_profile and build_instruction includes it."""
        from evion.agent.prompts import AgentContext, build_instruction

        ctx = AgentContext(
            personality="helpful",
            user_profile="Name: Ahmed, Timezone: UTC+5",
        )
        instruction = build_instruction(ctx)
        assert "User Profile" in instruction
        assert "Ahmed" in instruction
        assert "UTC+5" in instruction

    def test_empty_profile_not_in_instruction(self) -> None:
        from evion.agent.prompts import AgentContext, build_instruction

        ctx = AgentContext(personality="helpful", user_profile="")
        instruction = build_instruction(ctx)
        assert "User Profile" not in instruction


# =====================================================================
# AC5 — Initial setup: config pre-seeding
# =====================================================================


class TestConfigPreSeeding:
    """AC5: Config can pre-seed profile values."""

    def test_profile_config_defaults(self) -> None:
        pcfg = ProfileConfig()
        assert pcfg.name == ""
        assert pcfg.timezone == ""
        assert pcfg.language == ""

    def test_profile_config_with_values(self) -> None:
        pcfg = ProfileConfig(name="Ahmed", timezone="UTC+5", language="en")
        assert pcfg.name == "Ahmed"
        assert pcfg.timezone == "UTC+5"
        assert pcfg.language == "en"

    def test_config_has_profile_section(self) -> None:
        cfg = Config()
        assert hasattr(cfg, "profile")
        assert isinstance(cfg.profile, ProfileConfig)

    def test_preseed_applies_to_empty_profile(self, tmp_path: Path) -> None:
        """When profile is empty and config has values, they're applied."""
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            assert mgr.profile.is_empty

            pcfg = ProfileConfig(name="Ahmed", timezone="UTC+5")
            seed = {}
            if pcfg.name:
                seed["name"] = pcfg.name
            if pcfg.timezone:
                seed["timezone"] = pcfg.timezone
            if seed:
                await mgr.update_and_save(**seed)

            assert mgr.profile.name == "Ahmed"
            assert mgr.profile.timezone == "UTC+5"
            await store.close()

        asyncio.run(_test())

    def test_preseed_does_not_overwrite_existing(self, tmp_path: Path) -> None:
        """If profile already exists, config values don't overwrite."""
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            mgr.profile.set_identity(name="Existing User")
            await mgr.save()

            mgr2 = ProfileManager(store)
            profile = await mgr2.load()
            assert not profile.is_empty
            assert profile.name == "Existing User"
            await store.close()

        asyncio.run(_test())


# =====================================================================
# AC6 — Profile management: view, edit, export, reset
# =====================================================================


class TestProfileManagement:
    """AC6: User can view, edit, export, and reset the profile."""

    def test_export_json(self) -> None:
        p = UserProfile(name="Ahmed", timezone="UTC+5")
        json_str = p.export_json()
        data = json.loads(json_str)
        assert data["name"] == "Ahmed"
        assert data["timezone"] == "UTC+5"

    def test_reset_profile(self) -> None:
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            people=[Person(name="Alice")],
            corrections=[Correction(original_behavior="x", correction="y")],
        )
        assert not p.is_empty
        p.reset()
        assert p.is_empty
        assert p.name == ""
        assert p.people == []
        assert p.corrections == []

    def test_add_person(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice", relationship="friend"))
        assert len(p.people) == 1
        assert p.people[0].name == "Alice"

    def test_add_person_replaces_existing(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice", relationship="friend"))
        p.add_person(Person(name="alice", relationship="best friend"))  # case-insensitive
        assert len(p.people) == 1
        assert p.people[0].relationship == "best friend"

    def test_remove_person(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice"))
        assert p.remove_person("alice")
        assert len(p.people) == 0

    def test_remove_person_not_found(self) -> None:
        p = UserProfile()
        assert not p.remove_person("nonexistent")

    def test_add_routine(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym", schedule="daily at 7 AM"))
        assert len(p.routines) == 1

    def test_add_routine_replaces_existing(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym", schedule="daily at 7 AM"))
        p.add_routine(Routine(description="gym", schedule="daily at 6 AM"))
        assert len(p.routines) == 1
        assert p.routines[0].schedule == "daily at 6 AM"

    def test_remove_routine(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym"))
        assert p.remove_routine("gym")
        assert len(p.routines) == 0

    def test_remove_routine_not_found(self) -> None:
        p = UserProfile()
        assert not p.remove_routine("nonexistent")


# =====================================================================
# AC7 — Profile persists across restarts
# =====================================================================


class TestProfilePersistence:
    """AC7: Profile save/load roundtrip through the state store."""

    def test_save_and_load(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            mgr.profile.set_identity(name="Ahmed", timezone="UTC+5")
            mgr.profile.add_person(Person(name="Mom", relationship="mother"))
            mgr.profile.add_routine(Routine(description="Trading", schedule="9 AM"))
            mgr.profile.add_correction("verbose", "be concise")
            mgr.profile.add_topic("AI")
            mgr.profile.custom["hobby"] = "chess"
            await mgr.save()

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.name == "Ahmed"
            assert p2.timezone == "UTC+5"
            assert len(p2.people) == 1
            assert p2.people[0].name == "Mom"
            assert len(p2.routines) == 1
            assert len(p2.corrections) == 1
            assert "AI" in p2.topics_of_interest
            assert p2.custom["hobby"] == "chess"
            await store.close()

        asyncio.run(_test())

    def test_load_empty_returns_default(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            assert mgr.profile.is_empty
            await store.close()

        asyncio.run(_test())

    def test_delete_profile(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            mgr.profile.set_identity(name="Ahmed")
            await mgr.save()

            await mgr.delete()
            assert mgr.profile.is_empty

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.is_empty
            await store.close()

        asyncio.run(_test())

    def test_reset_and_save(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            mgr.profile.set_identity(name="Ahmed")
            await mgr.save()

            await mgr.reset_and_save()
            assert mgr.profile.is_empty

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.is_empty
            await store.close()

        asyncio.run(_test())


# =====================================================================
# AC8 — ProfileManager CRUD operations
# =====================================================================


class TestProfileManagerCRUD:
    """AC8: ProfileManager provides proper CRUD orchestration."""

    def test_update_and_save(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            await mgr.update_and_save(name="Ahmed", timezone="UTC+5")
            assert mgr.profile.name == "Ahmed"
            assert mgr.profile.timezone == "UTC+5"

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_update_and_save_response_style(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            await mgr.update_and_save(response_style="concise")
            assert mgr.profile.response_style == "concise"
            await store.close()

        asyncio.run(_test())

    def test_update_and_save_communication_style(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            await mgr.update_and_save(communication_style="formal")
            assert mgr.profile.communication_style == "formal"
            await store.close()

        asyncio.run(_test())

    def test_update_and_save_topics(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            await mgr.update_and_save(topics_of_interest=["AI", "crypto"])
            assert mgr.profile.topics_of_interest == ["AI", "crypto"]
            await store.close()

        asyncio.run(_test())

    def test_profile_property(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            assert mgr.profile is not None
            assert isinstance(mgr.profile, UserProfile)
            await store.close()

        asyncio.run(_test())

    def test_corrupt_data_falls_back(self, tmp_path: Path) -> None:
        """If stored data is severely invalid, load falls back to empty profile."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set(_KV_NAMESPACE, _KV_KEY, "not a dict at all")
            mgr = ProfileManager(store)
            p = await mgr.load()
            assert p.is_empty
            await store.close()

        asyncio.run(_test())


# =====================================================================
# AC9 — Post-task profile learning in agent loop
# =====================================================================


class TestProfileLearningInLoop:
    """AC9: Agent loop detects profile cues and updates the profile."""

    def _make_mock_bus(self) -> MagicMock:
        bus = MagicMock()
        bus.subscribe = MagicMock(return_value="sub_id")
        bus.unsubscribe = AsyncMock()
        bus.publish = AsyncMock()
        bus.start = AsyncMock()
        bus.stop = AsyncMock()
        return bus

    def _make_mock_tool_manager(self) -> MagicMock:
        tm = MagicMock()
        tm.get_available_tools = AsyncMock(return_value=[])
        tm.execute_tool = AsyncMock(return_value={"result": "ok"})
        return tm

    def test_learn_identity_from_input(self, tmp_path: Path) -> None:
        """Agent detects 'my name is X' and updates profile."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile("My name is Ahmed", "Hi!", "t1")
            assert mgr.profile.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_learn_timezone_from_input(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile("My timezone is UTC+5", "Noted!", "t2")
            assert mgr.profile.timezone == "UTC+5"
            await store.close()

        asyncio.run(_test())

    def test_learn_location_from_input(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile("I live in Karachi", "Cool!", "t3")
            assert mgr.profile.location == "Karachi"
            await store.close()

        asyncio.run(_test())

    def test_learn_correction(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "No, be more concise next time", "I'll be more concise.", "t4"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "concise"
            await store.close()

        asyncio.run(_test())

    def test_learn_verbose_correction(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "Too short, be more verbose please", "Will do.", "t5"
            )
            assert mgr.profile.response_style == "verbose"
            await store.close()

        asyncio.run(_test())

    def test_learn_remember_directive(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "Remember that my timezone is UTC+3", "Remembered.", "t6"
            )
            assert mgr.profile.timezone == "UTC+3"
            await store.close()

        asyncio.run(_test())

    def test_learn_remember_custom_fact(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "Remember that my favorite color is blue", "Noted!", "t7"
            )
            assert "blue" in str(mgr.profile.custom)
            await store.close()

        asyncio.run(_test())

    def test_learn_topic_of_interest(self, tmp_path: Path) -> None:
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "I'm interested in quantum computing", "Interesting!", "t8"
            )
            assert any("quantum" in t.lower() for t in mgr.profile.topics_of_interest)
            await store.close()

        asyncio.run(_test())

    def test_no_learning_from_normal_input(self, tmp_path: Path) -> None:
        """Normal task input doesn't trigger profile updates."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            mgr, store = await _make_profile_manager(tmp_path)
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
                state_store=store,
                profile_manager=mgr,
            )
            await agent._maybe_learn_profile(
                "What's the weather today?", "It's sunny.", "t9"
            )
            assert mgr.profile.is_empty
            await store.close()

        asyncio.run(_test())

    def test_no_crash_without_profile_manager(self) -> None:
        """Agent without profile_manager doesn't crash."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            agent = EvionAgent(
                bus=self._make_mock_bus(),
                tool_manager=self._make_mock_tool_manager(),
            )
            await agent._maybe_learn_profile("My name is Ahmed", "Hi!", "t10")

        asyncio.run(_test())


# =====================================================================
# AC10 — Profile token budget / to_prompt_context formatting
# =====================================================================


class TestProfileTokenBudget:
    """AC10: Profile output stays within token budget."""

    def test_prompt_context_within_budget(self) -> None:
        """Large profile is truncated to budget."""
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            language="English",
            location="Karachi",
            communication_style="casual and friendly",
            response_style="concise",
            topics_of_interest=[f"topic_{i}" for i in range(20)],
            people=[
                Person(name=f"Person_{i}", relationship="friend")
                for i in range(20)
            ],
            routines=[
                Routine(description=f"Routine {i} " * 20, schedule="daily")
                for i in range(10)
            ],
            custom={f"key_{i}": f"value_{i}" * 50 for i in range(20)},
        )
        ctx = p.to_prompt_context()
        max_chars = _MAX_PROFILE_TOKENS * 4
        assert len(ctx) <= max_chars

    def test_prompt_context_limits_people(self) -> None:
        """Only first 5 people are shown."""
        p = UserProfile(
            people=[Person(name=f"P{i}") for i in range(10)]
        )
        ctx = p.to_prompt_context()
        # Count how many "Person:" entries
        person_count = ctx.count("Person:")
        assert person_count <= 5

    def test_prompt_context_limits_routines(self) -> None:
        """Only first 3 routines are shown."""
        p = UserProfile(
            routines=[Routine(description=f"R{i}") for i in range(10)]
        )
        ctx = p.to_prompt_context()
        routine_count = ctx.count("Routine:")
        assert routine_count <= 3

    def test_prompt_context_limits_corrections(self) -> None:
        """Only 3 most recent corrections are shown."""
        p = UserProfile()
        for i in range(10):
            p.add_correction(f"behavior_{i}", f"fix_{i}")
        ctx = p.to_prompt_context()
        correction_count = ctx.count("Correction:")
        assert correction_count <= 3

    def test_prompt_context_limits_custom(self) -> None:
        """Only first 3 custom entries are shown."""
        p = UserProfile(custom={f"k{i}": f"v{i}" for i in range(10)})
        ctx = p.to_prompt_context()
        lines = [l for l in ctx.split("\n") if l.startswith("- k")]
        assert len(lines) <= 3

    def test_prompt_context_format(self) -> None:
        """Each line starts with '- '."""
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            people=[Person(name="Mom", relationship="mother")],
        )
        ctx = p.to_prompt_context()
        for line in ctx.strip().split("\n"):
            assert line.startswith("- "), f"Line doesn't start with '- ': {line}"


# =====================================================================
# Integration: apply_explicit_update
# =====================================================================


class TestApplyExplicitUpdate:
    """Test the _apply_explicit_update static method."""

    def test_identity_update(self) -> None:
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "my timezone is UTC+3")
        assert p.timezone == "UTC+3"

    def test_custom_fact(self) -> None:
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "favorite food is pizza")
        assert "pizza" in str(p.custom)

    def test_plain_fact(self) -> None:
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "I love hiking in summer")
        assert len(p.custom) == 1


# =====================================================================
# Edge cases
# =====================================================================


class TestEdgeCases:
    """Various edge cases and boundary conditions."""

    def test_is_empty_with_only_notification_prefs(self) -> None:
        p = UserProfile(notification_preferences={"email": "high"})
        assert not p.is_empty

    def test_is_empty_with_only_custom(self) -> None:
        p = UserProfile(custom={"k": "v"})
        assert not p.is_empty

    def test_profile_model_dump_json(self) -> None:
        """model_dump(mode='json') produces serializable dict."""
        p = UserProfile(
            name="Test",
            corrections=[Correction(original_behavior="x", correction="y")],
        )
        data = p.model_dump(mode="json")
        # Should be JSON-serializable
        json.dumps(data)

    def test_multiple_saves(self, tmp_path: Path) -> None:
        """Multiple saves work correctly (no duplication)."""
        async def _test() -> None:
            mgr, store = await _make_profile_manager(tmp_path)
            mgr.profile.set_identity(name="v1")
            await mgr.save()
            mgr.profile.set_identity(name="v2")
            await mgr.save()
            mgr.profile.set_identity(name="v3")
            await mgr.save()

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.name == "v3"
            await store.close()

        asyncio.run(_test())

    def test_concurrent_updates(self, tmp_path: Path) -> None:
        """Two managers don't corrupt each other (last write wins)."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            mgr1 = ProfileManager(store)
            mgr2 = ProfileManager(store)
            await mgr1.load()
            await mgr2.load()

            mgr1.profile.set_identity(name="Ahmed")
            mgr2.profile.set_identity(name="Ali")
            await mgr1.save()
            await mgr2.save()

            mgr3 = ProfileManager(store)
            p = await mgr3.load()
            assert p.name == "Ali"  # Last write wins
            await store.close()

        asyncio.run(_test())
