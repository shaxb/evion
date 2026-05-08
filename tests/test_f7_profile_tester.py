"""Tester-written tests for F7 — User Profile & Personalization.

Independent test suite verifying all acceptance criteria from the spec:
  AC1  — UserProfile model stores all sections with proper types
  AC2  — Explicit learning: "Remember my timezone is UTC+5" → profile updated
  AC3  — Correction learning: user corrects agent → correction stored
  AC4  — Profile is injected into agent's system prompt
  AC5  — Agent behavior visibly changes after corrections
  AC6  — Initial setup: config pre-seeding / first run
  AC7  — User can view profile ("what do you know about me?")
  AC8  — User can edit/delete profile entries
  AC9  — Profile persists across restarts
  Extra — Runtime integration, module exports, edge cases
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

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
    store = StateStore(str(tmp_path / "test_profile.db"))
    await store.init()
    return store


async def _make_mgr(tmp_path: Path) -> tuple[ProfileManager, StateStore]:
    store = await _make_store(tmp_path)
    mgr = ProfileManager(store)
    await mgr.load()
    return mgr, store


def _mock_bus() -> MagicMock:
    bus = MagicMock()
    bus.subscribe = MagicMock(return_value="sub_id")
    bus.unsubscribe = AsyncMock()
    bus.publish = AsyncMock()
    bus.start = AsyncMock()
    bus.stop = AsyncMock()
    return bus


def _mock_tool_manager() -> MagicMock:
    tm = MagicMock()
    tm.get_available_tools = AsyncMock(return_value=[])
    tm.execute_tool = AsyncMock(return_value={"result": "ok"})
    return tm


def _make_agent(mgr: ProfileManager, store: StateStore) -> Any:
    from evion.agent.loop import EvionAgent

    return EvionAgent(
        bus=_mock_bus(),
        tool_manager=_mock_tool_manager(),
        state_store=store,
        profile_manager=mgr,
    )


# ===================================================================
# AC1 — UserProfile model stores all sections with proper types
# ===================================================================

class TestAC1_ModelTypes:
    """AC1: UserProfile model has all spec-required sections with proper types."""

    def test_identity_fields_exist(self) -> None:
        """Profile has name, timezone, language, location."""
        p = UserProfile()
        assert hasattr(p, "name") and isinstance(p.name, str)
        assert hasattr(p, "timezone") and isinstance(p.timezone, str)
        assert hasattr(p, "language") and isinstance(p.language, str)
        assert hasattr(p, "location") and isinstance(p.location, str)

    def test_preference_fields_exist(self) -> None:
        """Profile has response_style, notification_preferences, topics_of_interest."""
        p = UserProfile()
        assert hasattr(p, "response_style") and isinstance(p.response_style, str)
        assert hasattr(p, "notification_preferences") and isinstance(p.notification_preferences, dict)
        assert hasattr(p, "topics_of_interest") and isinstance(p.topics_of_interest, list)

    def test_people_field_typed(self) -> None:
        """people field is list[Person]."""
        p = UserProfile(people=[Person(name="Mom", relationship="mother")])
        assert isinstance(p.people, list)
        assert isinstance(p.people[0], Person)

    def test_routines_field_typed(self) -> None:
        """routines field is list[Routine]."""
        p = UserProfile(routines=[Routine(description="gym", schedule="daily")])
        assert isinstance(p.routines, list)
        assert isinstance(p.routines[0], Routine)

    def test_communication_style_field(self) -> None:
        """communication_style is a string field."""
        p = UserProfile(communication_style="casual")
        assert p.communication_style == "casual"

    def test_corrections_field_typed(self) -> None:
        """corrections field is list[Correction]."""
        p = UserProfile()
        p.add_correction("too verbose", "be concise")
        assert isinstance(p.corrections[0], Correction)
        assert isinstance(p.corrections[0].timestamp, datetime)

    def test_custom_field_is_dict(self) -> None:
        """custom field is open-ended dict."""
        p = UserProfile(custom={"theme": "dark", "count": 42})
        assert p.custom["theme"] == "dark"
        assert p.custom["count"] == 42

    def test_person_model_fields(self) -> None:
        """Person has name, relationship, contact_channels, notes."""
        person = Person(
            name="Fatima",
            relationship="mom",
            contact_channels=["telegram", "phone"],
            notes="Sends voice messages",
        )
        assert person.name == "Fatima"
        assert person.relationship == "mom"
        assert person.contact_channels == ["telegram", "phone"]
        assert person.notes == "Sends voice messages"

    def test_person_defaults(self) -> None:
        """Person fields have sensible defaults."""
        person = Person(name="Alice")
        assert person.relationship == ""
        assert person.contact_channels == []
        assert person.notes == ""

    def test_routine_model_fields(self) -> None:
        """Routine has description, schedule, source."""
        r = Routine(description="Trade", schedule="9 AM", source="explicit")
        assert r.description == "Trade"
        assert r.schedule == "9 AM"
        assert r.source == "explicit"

    def test_routine_defaults(self) -> None:
        """Routine.source defaults to 'observed'."""
        r = Routine(description="Check emails")
        assert r.source == "observed"
        assert r.schedule == ""

    def test_correction_has_timestamp(self) -> None:
        """Correction auto-generates timestamp."""
        c = Correction(original_behavior="x", correction="y")
        assert c.timestamp is not None
        assert c.timestamp.tzinfo is not None  # UTC-aware

    def test_is_empty_true_for_default(self) -> None:
        """Default profile is empty."""
        assert UserProfile().is_empty

    def test_is_empty_false_with_name(self) -> None:
        """Name alone makes profile non-empty."""
        assert not UserProfile(name="A").is_empty

    def test_is_empty_false_with_topics(self) -> None:
        """Topics alone make profile non-empty."""
        assert not UserProfile(topics_of_interest=["AI"]).is_empty

    def test_is_empty_false_with_custom(self) -> None:
        """Custom data alone makes profile non-empty."""
        assert not UserProfile(custom={"k": "v"}).is_empty

    def test_is_empty_false_with_people(self) -> None:
        assert not UserProfile(people=[Person(name="X")]).is_empty

    def test_is_empty_false_with_routines(self) -> None:
        assert not UserProfile(routines=[Routine(description="X")]).is_empty

    def test_is_empty_false_with_corrections(self) -> None:
        p = UserProfile()
        p.add_correction("x", "y")
        assert not p.is_empty

    def test_is_empty_false_with_notification_prefs(self) -> None:
        assert not UserProfile(notification_preferences={"email": "high"}).is_empty

    def test_pydantic_validation(self) -> None:
        """UserProfile is a proper Pydantic model."""
        from pydantic import BaseModel
        assert issubclass(UserProfile, BaseModel)
        assert issubclass(Person, BaseModel)
        assert issubclass(Routine, BaseModel)
        assert issubclass(Correction, BaseModel)


# ===================================================================
# AC2 — Explicit learning: set_identity, set_preference, mutation helpers
# ===================================================================

class TestAC2_ExplicitLearning:
    """AC2: Explicit learning via mutation helpers and remember directives."""

    def test_set_identity_name(self) -> None:
        p = UserProfile()
        p.set_identity(name="Ahmed")
        assert p.name == "Ahmed"

    def test_set_identity_preserves_unset_fields(self) -> None:
        p = UserProfile(name="Ahmed", timezone="UTC+5")
        p.set_identity(language="en")
        assert p.name == "Ahmed"  # Not overwritten
        assert p.timezone == "UTC+5"
        assert p.language == "en"

    def test_set_preference_response_style(self) -> None:
        p = UserProfile()
        p.set_preference("response_style", "concise")
        assert p.response_style == "concise"

    def test_set_preference_communication_style(self) -> None:
        p = UserProfile()
        p.set_preference("communication_style", "formal")
        assert p.communication_style == "formal"

    def test_set_preference_unknown_becomes_custom(self) -> None:
        p = UserProfile()
        p.set_preference("theme", "dark")
        assert p.custom["theme"] == "dark"

    def test_add_topic_deduplicates(self) -> None:
        p = UserProfile()
        p.add_topic("AI")
        p.add_topic("ai")
        p.add_topic("AI")
        assert len(p.topics_of_interest) == 1

    def test_remove_topic_case_insensitive(self) -> None:
        p = UserProfile(topics_of_interest=["AI", "Crypto"])
        assert p.remove_topic("ai") is True
        assert len(p.topics_of_interest) == 1

    def test_remove_nonexistent_topic_returns_false(self) -> None:
        p = UserProfile()
        assert p.remove_topic("nope") is False

    def test_remember_directive_updates_identity(self, tmp_path: Path) -> None:
        """'Remember my timezone is UTC+5' → profile.timezone updated."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Remember my timezone is UTC+5", "Got it!", "t1"
            )
            assert mgr.profile.timezone == "UTC+5"
            await store.close()

        asyncio.run(_test())

    def test_remember_directive_custom_fact(self, tmp_path: Path) -> None:
        """'Remember that my favorite color is blue' → stored in custom."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Remember that my favorite color is blue", "Noted!", "t2"
            )
            assert any("blue" in str(v) for v in mgr.profile.custom.values())
            await store.close()

        asyncio.run(_test())

    def test_remember_colon_form(self, tmp_path: Path) -> None:
        """'Remember: my name is Ahmed' works."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Remember: my name is Ahmed", "Got it!", "t3"
            )
            assert mgr.profile.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_identity_cue_my_name_is(self, tmp_path: Path) -> None:
        """'My name is Ahmed' → name updated."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("My name is Ahmed", "Hi!", "t4")
            assert mgr.profile.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_identity_cue_i_live_in(self, tmp_path: Path) -> None:
        """'I live in Karachi' → location updated."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("I live in Karachi", "Nice!", "t5")
            assert mgr.profile.location == "Karachi"
            await store.close()

        asyncio.run(_test())

    def test_identity_cue_i_speak(self, tmp_path: Path) -> None:
        """'I speak Urdu' → language updated."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("I speak Urdu", "Understood!", "t6")
            assert mgr.profile.language == "Urdu"
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC3 — Correction learning
# ===================================================================

class TestAC3_CorrectionLearning:
    """AC3: User corrections stored, behavior adapts."""

    def test_add_correction_stores_details(self) -> None:
        p = UserProfile()
        p.add_correction("Gave verbose answer", "Be concise")
        assert len(p.corrections) == 1
        assert p.corrections[0].original_behavior == "Gave verbose answer"
        assert p.corrections[0].correction == "Be concise"

    def test_corrections_capped_at_10(self) -> None:
        p = UserProfile()
        for i in range(15):
            p.add_correction(f"bad_{i}", f"fix_{i}")
        assert len(p.corrections) == 10

    def test_corrections_keep_most_recent(self) -> None:
        p = UserProfile()
        for i in range(15):
            p.add_correction(f"bad_{i}", f"fix_{i}")
        correction_fixes = {c.correction for c in p.corrections}
        # The most recent ones (highest i) should survive
        assert "fix_14" in correction_fixes

    def test_correction_detected_from_no_prefix(self, tmp_path: Path) -> None:
        """'No, be more concise' triggers correction detection."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "No, be more concise next time", "Will do.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "concise"
            await store.close()

        asyncio.run(_test())

    def test_correction_detected_too_verbose(self, tmp_path: Path) -> None:
        """'Too verbose, shorten it' triggers style correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Too verbose, shorten it please", "Understood.", "t2"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "concise"
            await store.close()

        asyncio.run(_test())

    def test_correction_detected_too_short(self, tmp_path: Path) -> None:
        """'Too short, be more verbose' → verbose style."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Too short, give me more detail", "Got it.", "t3"
            )
            assert mgr.profile.response_style == "verbose"
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC4 — Profile is injected into agent's system prompt
# ===================================================================

class TestAC4_PromptInjection:
    """AC4: Profile context included in agent's system prompt."""

    def test_to_prompt_context_identity(self) -> None:
        p = UserProfile(name="Ahmed", timezone="UTC+5", language="en", location="Karachi")
        ctx = p.to_prompt_context()
        assert "Ahmed" in ctx
        assert "UTC+5" in ctx
        assert "en" in ctx
        assert "Karachi" in ctx

    def test_to_prompt_context_empty_returns_empty(self) -> None:
        assert UserProfile().to_prompt_context() == ""

    def test_to_prompt_context_people(self) -> None:
        p = UserProfile(people=[
            Person(name="Fatima", relationship="mom", contact_channels=["telegram"]),
        ])
        ctx = p.to_prompt_context()
        assert "Fatima" in ctx
        assert "mom" in ctx
        assert "telegram" in ctx

    def test_to_prompt_context_routines(self) -> None:
        p = UserProfile(routines=[
            Routine(description="Trading session", schedule="9 AM daily"),
        ])
        ctx = p.to_prompt_context()
        assert "Trading session" in ctx
        assert "9 AM daily" in ctx

    def test_to_prompt_context_corrections_shown(self) -> None:
        p = UserProfile()
        p.add_correction("verbose output", "keep it short")
        ctx = p.to_prompt_context()
        assert "verbose output" in ctx
        assert "keep it short" in ctx

    def test_to_prompt_context_custom_entries(self) -> None:
        p = UserProfile(custom={"hobby": "chess"})
        ctx = p.to_prompt_context()
        assert "hobby" in ctx
        assert "chess" in ctx

    def test_to_prompt_context_communication_style(self) -> None:
        p = UserProfile(communication_style="casual", response_style="concise")
        ctx = p.to_prompt_context()
        assert "casual" in ctx
        assert "concise" in ctx

    def test_to_prompt_context_topics(self) -> None:
        p = UserProfile(topics_of_interest=["crypto", "AI"])
        ctx = p.to_prompt_context()
        assert "crypto" in ctx
        assert "AI" in ctx

    def test_agent_context_includes_profile(self) -> None:
        """AgentContext.user_profile slot is used in build_instruction."""
        from evion.agent.prompts import AgentContext, build_instruction

        ctx = AgentContext(
            personality="helpful",
            user_profile="Name: Ahmed, Style: concise",
        )
        instruction = build_instruction(ctx)
        assert "User Profile" in instruction
        assert "Ahmed" in instruction

    def test_empty_profile_not_in_instruction(self) -> None:
        """When profile is empty, 'User Profile' section is omitted."""
        from evion.agent.prompts import AgentContext, build_instruction

        ctx = AgentContext(personality="helpful", user_profile="")
        instruction = build_instruction(ctx)
        assert "User Profile" not in instruction

    def test_agent_loop_injects_profile(self) -> None:
        """EvionAgent reads profile via profile_manager.profile.to_prompt_context()."""
        import inspect
        from evion.agent.loop import EvionAgent

        source = inspect.getsource(EvionAgent._process_task)
        assert "profile_manager" in source or "user_profile" in source
        assert "to_prompt_context" in source


# ===================================================================
# AC5 — Agent behavior changes after corrections
# ===================================================================

class TestAC5_BehaviorAdapts:
    """AC5: After corrections, response_style is updated so future prompts change."""

    def test_concise_correction_updates_style(self, tmp_path: Path) -> None:
        """'Be more concise' → response_style = 'concise'."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "No, be more concise", "Ok.", "t1"
            )
            assert mgr.profile.response_style == "concise"
            # The prompt context should now include "concise"
            ctx = mgr.profile.to_prompt_context()
            assert "concise" in ctx
            await store.close()

        asyncio.run(_test())

    def test_verbose_correction_updates_style(self, tmp_path: Path) -> None:
        """'Be more verbose' → response_style = 'verbose'."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I said be more verbose!", "Understood.", "t2"
            )
            assert mgr.profile.response_style == "verbose"
            ctx = mgr.profile.to_prompt_context()
            assert "verbose" in ctx
            await store.close()

        asyncio.run(_test())

    def test_correction_persisted_to_store(self, tmp_path: Path) -> None:
        """After a correction, the profile is saved (persisted)."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "No, that's wrong", "Sorry.", "t3"
            )
            # Load in a fresh manager to verify persistence
            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert len(p2.corrections) == 1
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC6 — Initial setup / config pre-seeding
# ===================================================================

class TestAC6_InitialSetup:
    """AC6: Config pre-seeding applies on first run when profile is empty."""

    def test_profile_config_all_fields(self) -> None:
        """ProfileConfig has all pre-seed fields."""
        pcfg = ProfileConfig(
            name="Test",
            timezone="UTC+3",
            language="en",
            location="Istanbul",
            response_style="balanced",
            communication_style="formal",
        )
        assert pcfg.name == "Test"
        assert pcfg.timezone == "UTC+3"
        assert pcfg.response_style == "balanced"
        assert pcfg.communication_style == "formal"

    def test_profile_config_defaults_empty(self) -> None:
        """ProfileConfig defaults are all empty strings → no pre-seeding."""
        pcfg = ProfileConfig()
        assert pcfg.name == ""
        assert pcfg.timezone == ""

    def test_config_root_has_profile(self) -> None:
        """Config root model has a profile field."""
        cfg = Config()
        assert isinstance(cfg.profile, ProfileConfig)

    def test_preseed_flow_simulation(self, tmp_path: Path) -> None:
        """Simulate what Runtime.start() does: seed empty profile from config."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            assert mgr.profile.is_empty

            # Simulate the runtime pre-seed logic
            pcfg = ProfileConfig(name="Seeded", timezone="UTC+5", language="en")
            seed: dict[str, str] = {}
            if pcfg.name:
                seed["name"] = pcfg.name
            if pcfg.timezone:
                seed["timezone"] = pcfg.timezone
            if pcfg.language:
                seed["language"] = pcfg.language
            if seed:
                await mgr.update_and_save(**seed)

            assert mgr.profile.name == "Seeded"
            assert mgr.profile.timezone == "UTC+5"
            assert mgr.profile.language == "en"
            await store.close()

        asyncio.run(_test())

    def test_preseed_skipped_when_profile_exists(self, tmp_path: Path) -> None:
        """If profile already has data, pre-seed is skipped."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            mgr.profile.set_identity(name="Existing")
            await mgr.save()

            # Re-load and check
            mgr2 = ProfileManager(store)
            p = await mgr2.load()
            assert not p.is_empty
            assert p.name == "Existing"
            await store.close()

        asyncio.run(_test())

    def test_config_example_has_profile_section(self) -> None:
        """config.example.yaml documents the profile section."""
        with open("config.example.yaml") as f:
            content = f.read()
        assert "profile:" in content
        assert "name:" in content
        assert "timezone:" in content


# ===================================================================
# AC7 — User can view profile
# ===================================================================

class TestAC7_ViewProfile:
    """AC7: Profile can be viewed via to_prompt_context or export_json."""

    def test_to_prompt_context_full_view(self) -> None:
        """to_prompt_context gives a human-readable summary."""
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            communication_style="casual",
            response_style="concise",
            topics_of_interest=["trading", "AI"],
            people=[Person(name="Fatima", relationship="mom", contact_channels=["telegram"])],
            routines=[Routine(description="Trade Asia session", schedule="00:00-09:00")],
        )
        p.add_correction("verbose output", "shorter")
        ctx = p.to_prompt_context()

        assert "Ahmed" in ctx
        assert "UTC+5" in ctx
        assert "casual" in ctx
        assert "concise" in ctx
        assert "trading" in ctx
        assert "Fatima" in ctx
        assert "mom" in ctx
        assert "telegram" in ctx
        assert "Trade Asia session" in ctx
        assert "verbose output" in ctx

    def test_export_json_complete(self) -> None:
        """export_json includes all profile data."""
        p = UserProfile(name="Ahmed", timezone="UTC+5")
        p.add_person(Person(name="Mom", relationship="mother"))
        p.add_topic("crypto")
        data = json.loads(p.export_json())
        assert data["name"] == "Ahmed"
        assert data["timezone"] == "UTC+5"
        assert len(data["people"]) == 1
        assert "crypto" in data["topics_of_interest"]


# ===================================================================
# AC8 — User can edit/delete profile entries
# ===================================================================

class TestAC8_EditDelete:
    """AC8: User can edit and delete profile entries."""

    def test_add_person(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice", relationship="friend"))
        assert len(p.people) == 1

    def test_add_person_replaces_same_name(self) -> None:
        """Same name (case-insensitive) replaces the existing person."""
        p = UserProfile()
        p.add_person(Person(name="Alice", relationship="friend"))
        p.add_person(Person(name="alice", relationship="best friend"))
        assert len(p.people) == 1
        assert p.people[0].relationship == "best friend"

    def test_remove_person(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice"))
        assert p.remove_person("Alice") is True
        assert len(p.people) == 0

    def test_remove_person_case_insensitive(self) -> None:
        p = UserProfile()
        p.add_person(Person(name="Alice"))
        assert p.remove_person("alice") is True

    def test_remove_nonexistent_person(self) -> None:
        assert UserProfile().remove_person("nobody") is False

    def test_add_routine(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym", schedule="daily at 7 AM"))
        assert len(p.routines) == 1

    def test_add_routine_replaces_same_description(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym", schedule="7 AM"))
        p.add_routine(Routine(description="gym", schedule="6 AM"))
        assert len(p.routines) == 1
        assert p.routines[0].schedule == "6 AM"

    def test_remove_routine(self) -> None:
        p = UserProfile()
        p.add_routine(Routine(description="Gym"))
        assert p.remove_routine("Gym") is True
        assert len(p.routines) == 0

    def test_remove_nonexistent_routine(self) -> None:
        assert UserProfile().remove_routine("nothing") is False

    def test_reset_clears_all(self) -> None:
        """reset() clears all profile data."""
        p = UserProfile(
            name="Ahmed",
            timezone="UTC+5",
            people=[Person(name="X")],
            custom={"k": "v"},
        )
        p.add_correction("a", "b")
        p.add_topic("AI")
        assert not p.is_empty
        p.reset()
        assert p.is_empty
        assert p.name == ""
        assert p.people == []
        assert p.corrections == []
        assert p.topics_of_interest == []
        assert p.custom == {}

    def test_delete_via_manager(self, tmp_path: Path) -> None:
        """ProfileManager.delete() removes profile from store."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            mgr.profile.set_identity(name="Ahmed")
            await mgr.save()

            await mgr.delete()
            assert mgr.profile.is_empty

            # Verify truly gone from store
            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.is_empty
            await store.close()

        asyncio.run(_test())

    def test_reset_and_save(self, tmp_path: Path) -> None:
        """reset_and_save() resets and persists."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            mgr.profile.set_identity(name="Ahmed")
            await mgr.save()

            await mgr.reset_and_save()
            assert mgr.profile.is_empty

            mgr2 = ProfileManager(store)
            p2 = await mgr2.load()
            assert p2.is_empty
            await store.close()

        asyncio.run(_test())


# ===================================================================
# AC9 — Profile persists across restarts
# ===================================================================

class TestAC9_Persistence:
    """AC9: Profile roundtrips through StateStore KV."""

    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        """Full profile saved and loaded intact."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            mgr.profile.set_identity(name="Ahmed", timezone="UTC+5")
            mgr.profile.add_person(Person(
                name="Fatima", relationship="mom",
                contact_channels=["telegram"],
            ))
            mgr.profile.add_routine(Routine(
                description="Trade",
                schedule="9 AM",
                source="explicit",
            ))
            mgr.profile.add_correction("verbose", "concise")
            mgr.profile.add_topic("crypto")
            mgr.profile.custom["hobby"] = "chess"
            mgr.profile.response_style = "concise"
            mgr.profile.communication_style = "casual"
            await mgr.save()

            # New manager, same store
            mgr2 = ProfileManager(store)
            p = await mgr2.load()
            assert p.name == "Ahmed"
            assert p.timezone == "UTC+5"
            assert len(p.people) == 1
            assert p.people[0].name == "Fatima"
            assert p.people[0].contact_channels == ["telegram"]
            assert len(p.routines) == 1
            assert p.routines[0].source == "explicit"
            assert len(p.corrections) == 1
            assert "crypto" in p.topics_of_interest
            assert p.custom["hobby"] == "chess"
            assert p.response_style == "concise"
            assert p.communication_style == "casual"
            await store.close()

        asyncio.run(_test())

    def test_load_empty_store_returns_empty(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            assert mgr.profile.is_empty
            await store.close()

        asyncio.run(_test())

    def test_update_and_save_persists(self, tmp_path: Path) -> None:
        """update_and_save() immediately persists."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            await mgr.update_and_save(name="Ahmed", timezone="UTC+5")

            mgr2 = ProfileManager(store)
            p = await mgr2.load()
            assert p.name == "Ahmed"
            assert p.timezone == "UTC+5"
            await store.close()

        asyncio.run(_test())

    def test_multiple_saves_last_wins(self, tmp_path: Path) -> None:
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            await mgr.update_and_save(name="v1")
            await mgr.update_and_save(name="v2")
            await mgr.update_and_save(name="v3")

            mgr2 = ProfileManager(store)
            p = await mgr2.load()
            assert p.name == "v3"
            await store.close()

        asyncio.run(_test())

    def test_corrupt_data_graceful_fallback(self, tmp_path: Path) -> None:
        """Corrupt stored data → falls back to empty profile."""
        async def _test() -> None:
            store = await _make_store(tmp_path)
            await store.kv_set(_KV_NAMESPACE, _KV_KEY, "not valid json data")
            mgr = ProfileManager(store)
            p = await mgr.load()
            assert p.is_empty
            await store.close()

        asyncio.run(_test())


# ===================================================================
# Token budget & formatting
# ===================================================================

class TestTokenBudget:
    """Profile output stays within ~500 token budget."""

    def test_max_chars_enforced(self) -> None:
        """Large profile gets truncated."""
        p = UserProfile(
            name="Ahmed",
            people=[Person(name=f"Person_{i}" * 10, relationship="friend") for i in range(20)],
            routines=[Routine(description=f"Routine_{i}" * 20, schedule="daily") for i in range(10)],
            custom={f"key_{i}": f"value_{i}" * 50 for i in range(20)},
        )
        ctx = p.to_prompt_context()
        max_chars = _MAX_PROFILE_TOKENS * 4
        assert len(ctx) <= max_chars

    def test_people_limited_to_5(self) -> None:
        p = UserProfile(people=[Person(name=f"P{i}") for i in range(10)])
        ctx = p.to_prompt_context()
        assert ctx.count("Person:") <= 5

    def test_routines_limited_to_3(self) -> None:
        p = UserProfile(routines=[Routine(description=f"R{i}") for i in range(10)])
        ctx = p.to_prompt_context()
        assert ctx.count("Routine:") <= 3

    def test_corrections_limited_to_3(self) -> None:
        p = UserProfile()
        for i in range(10):
            p.add_correction(f"bad_{i}", f"fix_{i}")
        ctx = p.to_prompt_context()
        assert ctx.count("Correction:") <= 3

    def test_lines_start_with_dash(self) -> None:
        """Every line in prompt context starts with '- '."""
        p = UserProfile(
            name="Ahmed",
            people=[Person(name="Mom", relationship="mother")],
            routines=[Routine(description="Gym")],
        )
        ctx = p.to_prompt_context()
        for line in ctx.strip().split("\n"):
            assert line.startswith("- "), f"Line doesn't start with '- ': {line!r}"


# ===================================================================
# Runtime integration
# ===================================================================

class TestRuntimeIntegration:
    """Runtime properly wires up ProfileManager."""

    def test_runtime_has_profile_manager_property(self) -> None:
        from evion.core.runtime import Runtime
        assert hasattr(Runtime, "profile_manager")

    def test_runtime_profile_manager_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        rt = Runtime.__new__(Runtime)
        rt._profile_manager = None
        with pytest.raises(RuntimeError, match="profile"):
            rt.profile_manager

    def test_runtime_passes_profile_to_agent(self) -> None:
        """Runtime.start() passes profile_manager= to EvionAgent."""
        import inspect
        from evion.core.runtime import Runtime

        source = inspect.getsource(Runtime.start)
        assert "profile_manager" in source

    def test_agent_accepts_profile_manager_param(self) -> None:
        """EvionAgent.__init__ accepts profile_manager."""
        import inspect
        from evion.agent.loop import EvionAgent

        sig = inspect.signature(EvionAgent.__init__)
        assert "profile_manager" in sig.parameters


# ===================================================================
# Module exports
# ===================================================================

class TestModuleExports:
    """Memory __init__ exports all F7 types."""

    def test_user_profile_exported(self) -> None:
        from evion.memory import UserProfile as UP
        assert UP is UserProfile

    def test_person_exported(self) -> None:
        from evion.memory import Person as P
        assert P is Person

    def test_routine_exported(self) -> None:
        from evion.memory import Routine as R
        assert R is Routine

    def test_correction_exported(self) -> None:
        from evion.memory import Correction as C
        assert C is Correction

    def test_profile_manager_exported(self) -> None:
        from evion.memory import ProfileManager as PM
        assert PM is ProfileManager

    def test_profile_config_exported(self) -> None:
        from evion.core.config import ProfileConfig
        assert ProfileConfig is not None

    def test_profile_config_in_config_all(self) -> None:
        import evion.core.config as cfg_mod
        assert "ProfileConfig" in cfg_mod.__all__

    def test_profile_module_all(self) -> None:
        import evion.memory.profile as prof_mod
        expected = {"UserProfile", "Person", "Routine", "Correction", "ProfileManager"}
        assert expected.issubset(set(prof_mod.__all__))


# ===================================================================
# Post-task learning edge cases
# ===================================================================

class TestLearningEdgeCases:
    """Edge cases in the _maybe_learn_profile heuristic."""

    def test_no_crash_without_profile_manager(self) -> None:
        """Agent without profile_manager gracefully skips learning."""
        async def _test() -> None:
            from evion.agent.loop import EvionAgent
            agent = EvionAgent(
                bus=_mock_bus(),
                tool_manager=_mock_tool_manager(),
            )
            # Should not raise
            await agent._maybe_learn_profile("My name is Ahmed", "Hi!", "t1")

        asyncio.run(_test())

    def test_normal_input_no_learning(self, tmp_path: Path) -> None:
        """Regular task input doesn't trigger profile updates."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "What's the weather?", "Sunny.", "t1"
            )
            assert mgr.profile.is_empty
            await store.close()

        asyncio.run(_test())

    def test_interest_cue(self, tmp_path: Path) -> None:
        """'I'm interested in X' adds topic."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I'm interested in quantum computing", "Cool!", "t1"
            )
            assert any("quantum" in t.lower() for t in mgr.profile.topics_of_interest)
            await store.close()

        asyncio.run(_test())

    def test_preference_cue_i_prefer(self, tmp_path: Path) -> None:
        """'I prefer X' stores as custom preference."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I prefer dark mode", "Noted!", "t1"
            )
            assert any("dark mode" in str(v) for v in mgr.profile.custom.values())
            await store.close()

        asyncio.run(_test())

    def test_apply_explicit_update_identity(self) -> None:
        """_apply_explicit_update parses 'my timezone is X'."""
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        result = EvionAgent._apply_explicit_update(p, "my timezone is UTC+3")
        assert result is True
        assert p.timezone == "UTC+3"

    def test_apply_explicit_update_name(self) -> None:
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "my name is Ahmed")
        assert p.name == "Ahmed"

    def test_apply_explicit_update_custom(self) -> None:
        """Unknown key stored in custom."""
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "favorite food is pizza")
        assert "pizza" in str(p.custom)

    def test_apply_explicit_update_no_sep(self) -> None:
        """Fact without 'is' separator → stored as whole fact."""
        from evion.agent.loop import EvionAgent
        p = UserProfile()
        EvionAgent._apply_explicit_update(p, "I love hiking")
        assert len(p.custom) == 1

    def test_profile_saved_after_learning(self, tmp_path: Path) -> None:
        """When profile is updated, it's saved to store."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "My name is Ahmed", "Hello!", "t1"
            )
            # Verify it was persisted
            mgr2 = ProfileManager(store)
            p = await mgr2.load()
            assert p.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_call_me_updates_name(self, tmp_path: Path) -> None:
        """'Call me X' updates name."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Call me Boss", "Sure, Boss!", "t1"
            )
            assert mgr.profile.name == "Boss"
            await store.close()

        asyncio.run(_test())

    def test_note_that_directive(self, tmp_path: Path) -> None:
        """'Note that my language is Urdu' updates language."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Note that my language is Urdu", "Stored!", "t1"
            )
            assert mgr.profile.language == "Urdu"
            await store.close()

        asyncio.run(_test())

    def test_keep_in_mind_directive(self, tmp_path: Path) -> None:
        """'Keep in mind my name is Ali' → name updated."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "Keep in mind my name is Ali", "Noted!", "t1"
            )
            assert mgr.profile.name == "Ali"
            await store.close()

        asyncio.run(_test())


# ===================================================================
# ProfileManager detailed tests
# ===================================================================

class TestProfileManagerDetails:
    """Detailed ProfileManager behavior."""

    def test_update_and_save_multiple_fields(self, tmp_path: Path) -> None:
        """Multiple fields updated in one call."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            await mgr.update_and_save(
                name="Ahmed",
                timezone="UTC+5",
                language="en",
                location="Karachi",
                response_style="concise",
                communication_style="casual",
            )
            p = mgr.profile
            assert p.name == "Ahmed"
            assert p.timezone == "UTC+5"
            assert p.language == "en"
            assert p.location == "Karachi"
            assert p.response_style == "concise"
            assert p.communication_style == "casual"
            await store.close()

        asyncio.run(_test())

    def test_update_and_save_topics_list(self, tmp_path: Path) -> None:
        """topics_of_interest can be set via update_and_save."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            await mgr.update_and_save(topics_of_interest=["AI", "crypto"])
            assert mgr.profile.topics_of_interest == ["AI", "crypto"]
            await store.close()

        asyncio.run(_test())

    def test_kv_namespace_and_key(self) -> None:
        """Profile uses expected KV namespace and key."""
        assert _KV_NAMESPACE == "user_profile"
        assert _KV_KEY == "profile_data"

    def test_max_profile_tokens_constant(self) -> None:
        """Token budget constant is set."""
        assert _MAX_PROFILE_TOKENS == 500


# ===================================================================
# Round 6 — Verify reviewer fixes B1, B2, S1, S2, S3, S4
# ===================================================================

class TestRound6_ReviewerFixes:
    """Verify all 6 reviewer issues fixed by builder in Round 5."""

    # -- B1: "i'm " pattern removed to avoid shadowing --

    def test_b1_im_from_no_longer_sets_name(self, tmp_path: Path) -> None:
        """'I'm from London' should NOT set name='from London'."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("I'm from London", "Nice!", "t1")
            # Should NOT have set name to "from London"
            assert mgr.profile.name != "from London"
            await store.close()

        asyncio.run(_test())

    def test_b1_im_tired_no_false_name(self, tmp_path: Path) -> None:
        """'I'm tired' should NOT set name='tired'."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("I'm tired", "Rest well!", "t1")
            assert mgr.profile.name == ""
            await store.close()

        asyncio.run(_test())

    def test_b1_identity_uses_startswith(self) -> None:
        """Identity pattern matching uses startswith, not substring 'in'."""
        import inspect
        from evion.agent.loop import EvionAgent

        source = inspect.getsource(EvionAgent._maybe_learn_profile)
        # Identity section should use startswith, not 'in text_lower'
        # Find the identity patterns section
        identity_idx = source.index("identity_patterns")
        identity_block = source[identity_idx:identity_idx + 500]
        assert "startswith" in identity_block

    def test_b1_my_name_is_still_works(self, tmp_path: Path) -> None:
        """'My name is Ahmed' still works after pattern cleanup."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("My name is Ahmed", "Hi!", "t1")
            assert mgr.profile.name == "Ahmed"
            await store.close()

        asyncio.run(_test())

    def test_b1_call_me_still_works(self, tmp_path: Path) -> None:
        """'Call me Boss' still works."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile("Call me Boss", "Sure!", "t1")
            assert mgr.profile.name == "Boss"
            await store.close()

        asyncio.run(_test())

    # -- B2: Correction false positives fixed --

    def test_b2_know_comma_no_false_correction(self, tmp_path: Path) -> None:
        """'I know, it's fine' should NOT trigger correction (was matching 'no, ')."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I know, it's fine", "Good.", "t1"
            )
            assert len(mgr.profile.corrections) == 0
            await store.close()

        asyncio.run(_test())

    def test_b2_what_i_said_earlier_no_false_correction(self, tmp_path: Path) -> None:
        """'What I said earlier' should NOT trigger correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "What I said earlier was correct", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 0
            await store.close()

        asyncio.run(_test())

    def test_b2_i_meant_to_ask_no_longer_false_positive(self, tmp_path: Path) -> None:
        """'I meant to ask you' should NOT trigger correction.

        B2 fix: 'i meant ' now only triggers when followed by a
        corrective keyword (e.g. 'concise', 'shorter'), not general intent.
        """
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant to ask you something", "Sure.", "t1"
            )
            # Fixed: no longer a false positive
            assert len(mgr.profile.corrections) == 0
            await store.close()

        asyncio.run(_test())

    def test_b2_prefix_no_still_triggers(self, tmp_path: Path) -> None:
        """'No, be more concise' (starts with 'no, ') still triggers correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "No, be more concise", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "concise"
            await store.close()

        asyncio.run(_test())

    def test_b2_too_verbose_substring_still_triggers(self, tmp_path: Path) -> None:
        """'That was too verbose' (substring cue) still triggers."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "That was too verbose, shorten it", "Will do.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            await store.close()

        asyncio.run(_test())

    def test_b2_prefix_and_substring_split(self) -> None:
        """Correction detection uses prefix for some cues, substring for others."""
        import inspect
        from evion.agent.loop import EvionAgent

        source = inspect.getsource(EvionAgent._maybe_learn_profile)
        assert "correction_prefix_cues" in source or "startswith" in source

    # -- S1: setattr guarded + model_validate roundtrip --

    def test_s1_update_and_save_validates(self, tmp_path: Path) -> None:
        """update_and_save re-validates after mutations."""
        import inspect
        source = inspect.getsource(ProfileManager.update_and_save)
        assert "model_validate" in source

    def test_s1_unknown_field_ignored(self, tmp_path: Path) -> None:
        """Unknown kwargs in update_and_save are ignored, not set via setattr."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            # Pass a completely unknown field — should be silently ignored
            await mgr.update_and_save(nonexistent_field_xyz="bad")
            # Profile should still be valid
            assert isinstance(mgr.profile, UserProfile)
            await store.close()

        asyncio.run(_test())

    # -- S2: notification_preferences exclusion documented --

    def test_s2_notification_prefs_comment(self) -> None:
        """to_prompt_context has a comment explaining notification_preferences exclusion."""
        import inspect
        source = inspect.getsource(UserProfile.to_prompt_context)
        assert "notification" in source.lower()

    # -- S3: Identity and preference cues both use startswith --

    def test_s3_preference_cues_use_startswith(self) -> None:
        """Preference cues use startswith, consistent with identity cues."""
        import inspect
        from evion.agent.loop import EvionAgent

        source = inspect.getsource(EvionAgent._maybe_learn_profile)
        # Find preference section
        pref_idx = source.index("Preference cues")
        pref_block = source[pref_idx:pref_idx + 300]
        assert "startswith" in pref_block

    def test_s3_identity_cues_use_startswith(self) -> None:
        """Identity cues use startswith, not substring matching."""
        import inspect
        from evion.agent.loop import EvionAgent

        source = inspect.getsource(EvionAgent._maybe_learn_profile)
        identity_idx = source.index("Identity cues")
        identity_block = source[identity_idx:identity_idx + 800]
        assert "startswith" in identity_block

    # -- S4: Corrections use simple slice instead of sort --

    def test_s4_corrections_slice_not_sort(self) -> None:
        """add_correction uses [-10:] slice instead of sort+slice."""
        import inspect
        source = inspect.getsource(UserProfile.add_correction)
        assert "[-10:]" in source
        # Should NOT have sorted() in the cap section anymore
        # The sorted() for display is in to_prompt_context, not here
        assert "sorted" not in source


# ---------------------------------------------------------------------------
# Round 8: Verify builder's "i meant " narrowing to corrective keywords
# ---------------------------------------------------------------------------

class TestRound8_IMeantNarrowing:
    """Verify that 'i meant ' only triggers correction when followed by a
    corrective keyword (concise, verbose, shorter, longer, brief, detailed,
    less, more, not)."""

    def test_i_meant_concise_triggers(self, tmp_path: Path) -> None:
        """'I meant concise' should trigger correction + style change."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant concise", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "concise"
            await store.close()
        asyncio.run(_test())

    def test_i_meant_shorter_triggers(self, tmp_path: Path) -> None:
        """'I meant shorter responses' should trigger correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant shorter responses", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            await store.close()
        asyncio.run(_test())

    def test_i_meant_more_detail_triggers(self, tmp_path: Path) -> None:
        """'I meant more detail' should trigger correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant more detail please", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            await store.close()
        asyncio.run(_test())

    def test_i_meant_not_that_triggers(self, tmp_path: Path) -> None:
        """'I meant not that way' should trigger correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant not that way", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            await store.close()
        asyncio.run(_test())

    def test_i_meant_to_ask_no_trigger(self, tmp_path: Path) -> None:
        """'I meant to ask you' should NOT trigger — 'to' is not corrective."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant to ask you about Python", "Sure.", "t1"
            )
            assert len(mgr.profile.corrections) == 0
            await store.close()
        asyncio.run(_test())

    def test_i_meant_the_other_thing_no_trigger(self, tmp_path: Path) -> None:
        """'I meant the other thing' should NOT trigger — 'the' is not corrective."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant the other thing", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 0
            await store.close()
        asyncio.run(_test())

    def test_i_meant_verbose_triggers(self, tmp_path: Path) -> None:
        """'I meant verbose' should trigger correction + style change."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant verbose responses", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            assert mgr.profile.response_style == "verbose"
            await store.close()
        asyncio.run(_test())

    def test_i_meant_less_formal_triggers(self, tmp_path: Path) -> None:
        """'I meant less formal' should trigger correction."""
        async def _test() -> None:
            mgr, store = await _make_mgr(tmp_path)
            agent = _make_agent(mgr, store)
            await agent._maybe_learn_profile(
                "I meant less formal", "Ok.", "t1"
            )
            assert len(mgr.profile.corrections) == 1
            await store.close()
        asyncio.run(_test())

    def test_source_has_corrective_keyword_guard(self) -> None:
        """Source code contains the corrective-keyword guard for 'i meant '."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._maybe_learn_profile)
        assert "_correction_keywords" in source
        assert '"i meant "' in source
