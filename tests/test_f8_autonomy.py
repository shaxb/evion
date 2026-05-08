"""Tests for F8 — Autonomy Gate (Adaptive Trust).

Covers all acceptance criteria:
  AC1  — Actions classified by risk, reversibility, and category
  AC2  — Low-trust categories require user approval for all actions
  AC3  — Trust increases after repeated approvals in a category
  AC4  — Trust decreases after rejections or corrections
  AC5  — Approval flow pauses the agent and waits for user input
  AC6  — Approval timeout correctly skips the action
  AC7  — Emergency override actions always require explicit approval
  AC8  — Audit log records every action decision
  AC9  — User can query trust levels and action history
  AC10 — Terminal commands are risk-assessed (rm = critical, curl = low)
  AC11 — Trust persists across restarts
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from evion.core.config import AutonomyConfig, Config
from evion.core.events import ApprovalRequest
from evion.core.state import StateStore
from evion.tools.autonomy import (
    ActionCategory,
    ActionClassification,
    AuditEntry,
    AutonomyGate,
    GateDecision,
    GateResult,
    Reversibility,
    RiskLevel,
    TrustEntry,
    _AUDIT_NAMESPACE,
    _DEFAULT_EMERGENCY,
    _DEFAULT_TRUST,
    _KV_NAMESPACE,
    _RISK_ORDER,
    _TRUST_DECAY_RATE,
    _TRUST_DECAY_TARGET,
    _TRUST_DECREASE_ERROR,
    _TRUST_DECREASE_REJECTION,
    _TRUST_INCREASE_APPROVAL,
    _TRUST_INCREASE_AUTO_SUCCESS,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _make_store(tmp_path: Path) -> StateStore:
    """Create and initialize a real StateStore."""
    store = StateStore(str(tmp_path / "test_autonomy.db"))
    await store.init()
    return store


async def _make_gate(
    tmp_path: Path,
    *,
    enabled: bool = True,
    approval_timeout: int = 5,
    trust_decay_days: int = 30,
    emergency_categories: list[str] | None = None,
) -> tuple[AutonomyGate, StateStore]:
    """Create a gate backed by a real state store."""
    store = await _make_store(tmp_path)
    gate = AutonomyGate(
        state_store=store,
        enabled=enabled,
        approval_timeout=approval_timeout,
        trust_decay_days=trust_decay_days,
        emergency_categories=emergency_categories,
    )
    await gate.load()
    return gate, store


# =====================================================================
# AC1 — Actions classified by risk, reversibility, and category
# =====================================================================

class TestAC1_Classification:
    """Actions are classified by risk, reversibility, and category."""

    def test_read_only_tool_classified(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("list_files")
        assert c.category == ActionCategory.read_only
        assert c.risk == RiskLevel.none
        assert c.reversibility == Reversibility.reversible

    def test_creative_tool_classified(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("create_document")
        assert c.category == ActionCategory.creative
        assert c.risk == RiskLevel.low

    def test_communication_tool_classified(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("send_message")
        assert c.category == ActionCategory.communication
        assert c.risk == RiskLevel.medium
        assert c.reversibility == Reversibility.irreversible

    def test_financial_tool_classified(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("transfer_funds")
        assert c.category == ActionCategory.financial
        assert c.risk == RiskLevel.high
        assert c.reversibility == Reversibility.irreversible

    def test_destructive_tool_classified(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("delete_record")
        assert c.category == ActionCategory.destructive
        assert c.risk == RiskLevel.critical
        assert c.reversibility == Reversibility.irreversible

    def test_system_tool_fallback(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("my_custom_tool")
        assert c.category == ActionCategory.system
        assert c.risk == RiskLevel.medium

    def test_classification_has_reason(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("get_weather")
        assert c.reason
        assert "get_weather" in c.reason

    def test_terminal_tool_special_path(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls -la"})
        assert c.category == ActionCategory.read_only
        assert c.risk == RiskLevel.none

    def test_classification_model_fields(self) -> None:
        c = ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
            reason="test",
        )
        assert c.risk == RiskLevel.medium
        assert c.reversibility == Reversibility.partially_reversible
        assert c.category == ActionCategory.system


# =====================================================================
# AC2 — Low-trust categories require user approval for all actions
# =====================================================================

class TestAC2_LowTrustApproval:
    """Low-trust categories require approval for all actions."""

    def test_low_trust_asks_for_medium_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # system category starts at trust 0.2 (< 0.3)
            result = await gate.check("my_tool")
            assert result.decision == GateDecision.ask_user
            assert result.trust_level == pytest.approx(0.2)
            await store.close()
        asyncio.run(_test())

    def test_low_trust_auto_approves_none_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # read_only starts at trust 1.0 but even low trust auto-approves none risk
            result = await gate.check("terminal", {"command": "ls"})
            assert result.decision == GateDecision.approved
            await store.close()
        asyncio.run(_test())

    def test_very_low_trust_asks_for_low_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # creative starts at 0.5 → auto-approve low
            # set trust to 0.1 → should ask
            entry = gate._ensure_trust_entry("creative")
            entry.trust_level = 0.1
            result = await gate.check("create_document")
            assert result.decision == GateDecision.ask_user
            await store.close()
        asyncio.run(_test())

    def test_medium_trust_auto_approves_low_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # Set system trust to 0.4 → auto-approve low risk
            entry = gate._ensure_trust_entry("system")
            entry.trust_level = 0.4
            result = await gate.check("terminal", {"command": "curl http://example.com"})
            assert result.decision == GateDecision.approved
            await store.close()
        asyncio.run(_test())

    def test_medium_trust_asks_for_medium_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            entry = gate._ensure_trust_entry("system")
            entry.trust_level = 0.4
            result = await gate.check("terminal", {"command": "ssh server"})
            assert result.decision == GateDecision.ask_user
            await store.close()
        asyncio.run(_test())

    def test_high_trust_auto_approves_medium_risk(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            entry = gate._ensure_trust_entry("system")
            entry.trust_level = 0.7
            result = await gate.check("terminal", {"command": "ssh server"})
            assert result.decision == GateDecision.approved
            await store.close()
        asyncio.run(_test())

    def test_very_high_trust_asks_for_critical(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # Even at trust 0.9, critical risk always asks (unless emergency overrides first)
            entry = gate._ensure_trust_entry("destructive")
            entry.trust_level = 0.9
            # destructive is emergency → ask anyway, but let's test with non-emergency critical
            gate2, store2 = await _make_gate(tmp_path / "sub", emergency_categories=[])
            entry2 = gate2._ensure_trust_entry("destructive")
            entry2.trust_level = 0.9
            result = await gate2.check("terminal", {"command": "rm -rf /"})
            assert result.decision == GateDecision.ask_user
            await store.close()
            await store2.close()
        asyncio.run(_test())


# =====================================================================
# AC3 — Trust increases after repeated approvals in a category
# =====================================================================

class TestAC3_TrustIncrease:
    """Trust increases after repeated approvals."""

    def test_approval_increases_trust(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            await gate.record_approval("some_tool", "system")
            after = gate.get_trust("system")
            assert after > initial
            assert after == pytest.approx(initial + _TRUST_INCREASE_APPROVAL)
            await store.close()
        asyncio.run(_test())

    def test_multiple_approvals_accumulate(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            for _ in range(5):
                await gate.record_approval("some_tool", "system")
            after = gate.get_trust("system")
            assert after == pytest.approx(initial + 5 * _TRUST_INCREASE_APPROVAL)
            await store.close()
        asyncio.run(_test())

    def test_trust_capped_at_1(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            for _ in range(100):
                await gate.record_approval("some_tool", "read_only")
            assert gate.get_trust("read_only") == 1.0
            await store.close()
        asyncio.run(_test())

    def test_approved_count_incremented(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "system")
            await gate.record_approval("t", "system")
            entry = gate._trust["system"]
            assert entry.approved_count == 2
            await store.close()
        asyncio.run(_test())

    def test_auto_success_tiny_bump(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # Simulate an auto-approved action
            gate._recent_auto["my_tool"] = ActionClassification(
                risk=RiskLevel.none,
                reversibility=Reversibility.reversible,
                category=ActionCategory.read_only,
            )
            initial = gate.get_trust("read_only")
            await gate.record_auto_success("my_tool")
            after = gate.get_trust("read_only")
            assert after == pytest.approx(min(1.0, initial + _TRUST_INCREASE_AUTO_SUCCESS))
            await store.close()
        asyncio.run(_test())

    def test_auto_success_no_op_without_recent(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            await gate.record_auto_success("unknown_tool")
            assert gate.get_trust("system") == initial
            await store.close()
        asyncio.run(_test())


# =====================================================================
# AC4 — Trust decreases after rejections or corrections
# =====================================================================

class TestAC4_TrustDecrease:
    """Trust decreases after rejections or errors."""

    def test_rejection_decreases_trust(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            await gate.record_rejection("some_tool", "system")
            after = gate.get_trust("system")
            assert after < initial
            assert after == pytest.approx(initial - _TRUST_DECREASE_REJECTION)
            await store.close()
        asyncio.run(_test())

    def test_error_decreases_trust(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            await gate.record_error("some_tool", "system")
            after = gate.get_trust("system")
            assert after < initial
            assert after == pytest.approx(initial - _TRUST_DECREASE_ERROR)
            await store.close()
        asyncio.run(_test())

    def test_trust_floor_at_zero(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            for _ in range(50):
                await gate.record_rejection("t", "financial")
            assert gate.get_trust("financial") == 0.0
            await store.close()
        asyncio.run(_test())

    def test_rejected_count_incremented(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_rejection("t", "system")
            await gate.record_rejection("t", "system")
            entry = gate._trust["system"]
            assert entry.rejected_count == 2
            await store.close()
        asyncio.run(_test())

    def test_last_action_updated_on_rejection(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            before = time.time()
            await gate.record_rejection("t", "system")
            entry = gate._trust["system"]
            assert entry.last_action >= before
            await store.close()
        asyncio.run(_test())


# =====================================================================
# AC5 — Approval flow pauses the agent and waits for user input
# =====================================================================

class TestAC5_ApprovalFlow:
    """Approval flow creates pending requests and waits."""

    def test_request_approval_creates_event(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.high,
            reversibility=Reversibility.irreversible,
            category=ActionCategory.financial,
        )
        event = gate.request_approval("req-1", "pay_bill", {}, classification)
        assert isinstance(event, asyncio.Event)
        assert not event.is_set()

    def test_resolve_approval_sets_event(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.high,
            reversibility=Reversibility.irreversible,
            category=ActionCategory.financial,
        )
        event = gate.request_approval("req-1", "pay_bill", {}, classification)
        gate.resolve_approval("req-1", approved=True)
        assert event.is_set()
        pending = gate.get_pending("req-1")
        assert pending is not None
        assert pending.approved is True

    def test_resolve_rejection(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
        )
        event = gate.request_approval("req-2", "ssh", {}, classification)
        gate.resolve_approval("req-2", approved=False)
        assert event.is_set()
        assert gate.get_pending("req-2").approved is False

    def test_cleanup_removes_pending(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.high,
            reversibility=Reversibility.irreversible,
            category=ActionCategory.financial,
        )
        gate.request_approval("req-3", "pay", {}, classification)
        gate.cleanup_pending("req-3")
        assert gate.get_pending("req-3") is None

    def test_resolve_nonexistent_is_safe(self) -> None:
        gate = AutonomyGate()
        gate.resolve_approval("nonexistent", approved=True)  # no crash

    def test_approval_event_can_be_awaited(self) -> None:
        async def _test() -> None:
            gate = AutonomyGate()
            classification = ActionClassification(
                risk=RiskLevel.medium,
                reversibility=Reversibility.partially_reversible,
                category=ActionCategory.system,
            )
            event = gate.request_approval("req-4", "tool", {}, classification)

            async def _approve_later() -> None:
                await asyncio.sleep(0.05)
                gate.resolve_approval("req-4", approved=True)

            asyncio.create_task(_approve_later())
            await asyncio.wait_for(event.wait(), timeout=2.0)
            assert gate.get_pending("req-4").approved is True
        asyncio.run(_test())


# =====================================================================
# AC6 — Approval timeout correctly skips the action
# =====================================================================

class TestAC6_Timeout:
    """Approval timeout skips the action."""

    def test_timeout_records_entry(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path, approval_timeout=1)
            await gate.record_timeout("my_tool", "system")
            audit = await gate.get_audit_log()
            timed_out = [e for e in audit if e.decision == "timed_out"]
            assert len(timed_out) == 1
            assert timed_out[0].tool_name == "my_tool"
            await store.close()
        asyncio.run(_test())

    def test_timeout_does_not_change_trust(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            initial = gate.get_trust("system")
            await gate.record_timeout("t", "system")
            assert gate.get_trust("system") == pytest.approx(initial)
            await store.close()
        asyncio.run(_test())

    def test_approval_timeout_property(self) -> None:
        gate = AutonomyGate(approval_timeout=120)
        assert gate.approval_timeout == 120


# =====================================================================
# AC7 — Emergency override actions always require explicit approval
# =====================================================================

class TestAC7_EmergencyOverride:
    """Emergency categories always require approval regardless of trust."""

    def test_financial_always_asks(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # Even with trust pushed to 1.0
            entry = gate._ensure_trust_entry("financial")
            entry.trust_level = 1.0
            result = await gate.check("transfer_funds")
            assert result.decision == GateDecision.ask_user
            assert "Emergency override" in result.reason
            await store.close()
        asyncio.run(_test())

    def test_destructive_always_asks(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            entry = gate._ensure_trust_entry("destructive")
            entry.trust_level = 1.0
            result = await gate.check("delete_all_records")
            assert result.decision == GateDecision.ask_user
            await store.close()
        asyncio.run(_test())

    def test_rm_command_blocked_by_emergency(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            result = await gate.check("terminal", {"command": "rm -rf /"})
            assert result.decision == GateDecision.ask_user
            assert result.classification.risk == RiskLevel.critical
            assert result.classification.category == ActionCategory.destructive
            await store.close()
        asyncio.run(_test())

    def test_custom_emergency_categories(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(
                tmp_path,
                emergency_categories=["system", "communication"],
            )
            entry = gate._ensure_trust_entry("system")
            entry.trust_level = 1.0
            result = await gate.check("my_tool")
            assert result.decision == GateDecision.ask_user
            assert "Emergency override" in result.reason
            await store.close()
        asyncio.run(_test())

    def test_default_emergency_categories(self) -> None:
        gate = AutonomyGate()
        assert "financial" in gate.emergency_categories
        assert "destructive" in gate.emergency_categories
        assert "read_only" not in gate.emergency_categories

    def test_non_emergency_with_high_trust_approved(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            # creative is not emergency, with high trust should auto-approve
            entry = gate._ensure_trust_entry("creative")
            entry.trust_level = 0.8
            result = await gate.check("create_document")
            # creative risk is low (1), trust 0.8 allows up to medium (2)
            assert result.decision == GateDecision.approved
            await store.close()
        asyncio.run(_test())


# =====================================================================
# AC8 — Audit log records every action decision
# =====================================================================

class TestAC8_AuditLog:
    """Audit log records every action decision."""

    def test_check_creates_audit_entry(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("list_files")
            audit = await gate.get_audit_log()
            assert len(audit) >= 1
            assert audit[0].tool_name == "list_files"
            await store.close()
        asyncio.run(_test())

    def test_audit_records_decision(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("list_files")
            audit = await gate.get_audit_log()
            assert audit[0].decision == "approved"
            await store.close()
        asyncio.run(_test())

    def test_audit_records_risk_and_category(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("terminal", {"command": "rm file"})
            audit = await gate.get_audit_log()
            assert audit[0].risk == "critical"
            assert audit[0].category == "destructive"
            await store.close()
        asyncio.run(_test())

    def test_multiple_checks_logged(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("list_files")
            await gate.check("send_email")
            await gate.check("terminal", {"command": "ls"})
            audit = await gate.get_audit_log()
            assert len(audit) == 3
            await store.close()
        asyncio.run(_test())

    def test_audit_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            for i in range(10):
                await gate.check("list_files")
            audit = await gate.get_audit_log(limit=5)
            assert len(audit) == 5
            await store.close()
        asyncio.run(_test())

    def test_audit_sorted_newest_first(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("list_files")
            await gate.check("send_email")
            audit = await gate.get_audit_log()
            assert audit[0].timestamp >= audit[1].timestamp
            await store.close()
        asyncio.run(_test())

    def test_audit_includes_params_summary(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.check("terminal", {"command": "curl http://x.com"})
            audit = await gate.get_audit_log()
            assert "command=" in audit[0].params_summary
            await store.close()
        asyncio.run(_test())

    def test_audit_no_store_returns_empty(self) -> None:
        async def _test() -> None:
            gate = AutonomyGate()
            audit = await gate.get_audit_log()
            assert audit == []
        asyncio.run(_test())


# =====================================================================
# AC9 — User can query trust levels and action history
# =====================================================================

class TestAC9_TrustQueries:
    """User can query trust levels and action history."""

    def test_trust_summary_all_categories(self) -> None:
        gate = AutonomyGate()
        summary = gate.get_trust_summary()
        assert set(summary.keys()) == {c.value for c in ActionCategory}

    def test_trust_summary_default_values(self) -> None:
        gate = AutonomyGate()
        summary = gate.get_trust_summary()
        assert summary["read_only"] == 1.0
        assert summary["financial"] == 0.1
        assert summary["destructive"] == 0.1
        assert summary["creative"] == 0.5
        assert summary["system"] == 0.2
        assert summary["communication"] == 0.2

    def test_trust_details_full(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "system")
            details = gate.get_trust_details()
            assert "system" in details
            assert details["system"]["approved_count"] == 1
            assert details["system"]["trust_level"] > 0.2
            await store.close()
        asyncio.run(_test())

    def test_trust_summary_reflects_changes(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "system")
            summary = gate.get_trust_summary()
            assert summary["system"] > 0.2
            await store.close()
        asyncio.run(_test())

    def test_get_trust_by_enum(self) -> None:
        gate = AutonomyGate()
        assert gate.get_trust(ActionCategory.read_only) == 1.0

    def test_get_trust_by_string(self) -> None:
        gate = AutonomyGate()
        assert gate.get_trust("financial") == 0.1


# =====================================================================
# AC10 — Terminal commands are risk-assessed
# =====================================================================

class TestAC10_TerminalRiskAssessment:
    """Terminal commands are risk-assessed: rm = critical, curl = low."""

    def test_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "rm file.txt"})
        assert c.risk == RiskLevel.critical
        assert c.category == ActionCategory.destructive

    def test_rm_rf_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "rm -rf /tmp/stuff"})
        assert c.risk == RiskLevel.critical

    def test_curl_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "curl http://example.com"})
        assert c.risk == RiskLevel.low

    def test_ls_is_none(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls -la"})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_git_push_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git push origin main"})
        assert c.risk == RiskLevel.medium

    def test_git_status_is_none(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git status"})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_git_log_is_none(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git log --oneline"})
        assert c.risk == RiskLevel.none

    def test_shutdown_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "shutdown -h now"})
        assert c.risk == RiskLevel.critical

    def test_cat_is_read_only(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "cat /etc/hosts"})
        assert c.risk == RiskLevel.none

    def test_sudo_bumps_risk(self) -> None:
        gate = AutonomyGate()
        # sudo ls: ls is none → bumped to low
        c = gate.classify("terminal", {"command": "sudo ls"})
        assert c.risk == RiskLevel.low
        # sudo curl: curl is low → bumped to medium
        c2 = gate.classify("terminal", {"command": "sudo curl http://x"})
        assert c2.risk == RiskLevel.medium

    def test_sudo_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "sudo rm file"})
        assert c.risk == RiskLevel.critical  # critical bumped stays critical

    def test_pipe_takes_highest_risk(self) -> None:
        gate = AutonomyGate()
        # ls | rm file → highest is rm (critical)
        c = gate.classify("terminal", {"command": "ls | rm file"})
        assert c.risk == RiskLevel.critical

    def test_chain_takes_highest_risk(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "cat file && rm file"})
        assert c.risk == RiskLevel.critical

    def test_path_prefix_stripped(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "/usr/bin/rm file"})
        assert c.risk == RiskLevel.critical

    def test_docker_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "docker rm container"})
        assert c.risk == RiskLevel.critical

    def test_docker_ps_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "docker ps"})
        assert c.risk == RiskLevel.low

    def test_pip_install_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "pip install requests"})
        assert c.risk == RiskLevel.medium

    def test_empty_command_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": ""})
        assert c.risk == RiskLevel.low

    def test_unknown_command_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "foobar --arg"})
        assert c.risk == RiskLevel.medium

    def test_git_commit_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git commit -m 'msg'"})
        assert c.risk == RiskLevel.medium

    def test_git_clone_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git clone https://repo"})
        assert c.risk == RiskLevel.low

    def test_ssh_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ssh user@host"})
        assert c.risk == RiskLevel.medium

    def test_format_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "format C:"})
        assert c.risk == RiskLevel.critical

    def test_echo_is_read_only(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "echo hello"})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_grep_is_read_only(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "grep -r 'pattern' src/"})
        assert c.risk == RiskLevel.none

    def test_mv_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "mv file1 file2"})
        assert c.risk == RiskLevel.medium


# =====================================================================
# AC11 — Trust persists across restarts
# =====================================================================

class TestAC11_TrustPersistence:
    """Trust persists across restarts via state store."""

    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "system")
            await gate.record_approval("t", "system")
            await gate.record_rejection("t", "communication")
            trust_before = gate.get_trust_summary()

            # Create a new gate from the same store
            gate2 = AutonomyGate(state_store=store, trust_decay_days=9999)
            await gate2.load()
            trust_after = gate2.get_trust_summary()

            assert trust_after["system"] == pytest.approx(trust_before["system"])
            assert trust_after["communication"] == pytest.approx(trust_before["communication"])
            await store.close()
        asyncio.run(_test())

    def test_empty_store_returns_defaults(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            summary = gate.get_trust_summary()
            assert summary["read_only"] == 1.0
            assert summary["financial"] == 0.1
            await store.close()
        asyncio.run(_test())

    def test_approval_auto_saves(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "creative")

            # Reload and verify
            gate2 = AutonomyGate(state_store=store, trust_decay_days=9999)
            await gate2.load()
            assert gate2.get_trust("creative") == pytest.approx(
                _DEFAULT_TRUST["creative"] + _TRUST_INCREASE_APPROVAL
            )
            await store.close()
        asyncio.run(_test())

    def test_rejection_auto_saves(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_rejection("t", "creative")

            gate2 = AutonomyGate(state_store=store, trust_decay_days=9999)
            await gate2.load()
            assert gate2.get_trust("creative") == pytest.approx(
                _DEFAULT_TRUST["creative"] - _TRUST_DECREASE_REJECTION
            )
            await store.close()
        asyncio.run(_test())

    def test_counts_persist(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path)
            await gate.record_approval("t", "system")
            await gate.record_approval("t", "system")
            await gate.record_rejection("t", "system")

            gate2 = AutonomyGate(state_store=store, trust_decay_days=9999)
            await gate2.load()
            entry = gate2._trust["system"]
            assert entry.approved_count == 2
            assert entry.rejected_count == 1
            await store.close()
        asyncio.run(_test())


# =====================================================================
# Trust decay
# =====================================================================

class TestTrustDecay:
    """Trust decays toward target after inactivity."""

    def test_no_decay_within_threshold(self) -> None:
        gate = AutonomyGate(trust_decay_days=30)
        entry = gate._ensure_trust_entry("system")
        entry.trust_level = 0.8
        entry.last_action = time.time() - (29 * 86400)  # 29 days ago
        gate._apply_trust_decay()
        assert entry.trust_level == 0.8  # No change

    def test_decay_after_threshold(self) -> None:
        gate = AutonomyGate(trust_decay_days=30)
        entry = gate._ensure_trust_entry("system")
        entry.trust_level = 0.8
        entry.last_action = time.time() - (40 * 86400)  # 40 days ago
        gate._apply_trust_decay()
        # 10 days past threshold * 0.01/day = 0.1 decay
        assert entry.trust_level == pytest.approx(0.7, abs=0.02)

    def test_decay_stops_at_target(self) -> None:
        gate = AutonomyGate(trust_decay_days=30)
        entry = gate._ensure_trust_entry("system")
        entry.trust_level = 0.35
        entry.last_action = time.time() - (200 * 86400)  # 200 days ago
        gate._apply_trust_decay()
        assert entry.trust_level == pytest.approx(_TRUST_DECAY_TARGET)

    def test_no_decay_if_already_below_target(self) -> None:
        gate = AutonomyGate(trust_decay_days=30)
        entry = gate._ensure_trust_entry("system")
        entry.trust_level = 0.1
        entry.last_action = time.time() - (100 * 86400)
        gate._apply_trust_decay()
        assert entry.trust_level == 0.1  # stays below target

    def test_no_decay_if_no_last_action(self) -> None:
        gate = AutonomyGate(trust_decay_days=30)
        entry = gate._ensure_trust_entry("system")
        entry.trust_level = 0.8
        entry.last_action = 0.0  # never used
        gate._apply_trust_decay()
        assert entry.trust_level == 0.8


# =====================================================================
# Gate disabled
# =====================================================================

class TestGateDisabled:
    """When gate is disabled, everything is approved."""

    def test_disabled_approves_all(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path, enabled=False)
            result = await gate.check("terminal", {"command": "rm -rf /"})
            assert result.decision == GateDecision.approved
            assert "disabled" in result.reason.lower()
            await store.close()
        asyncio.run(_test())

    def test_disabled_approves_financial(self, tmp_path: Path) -> None:
        async def _test() -> None:
            gate, store = await _make_gate(tmp_path, enabled=False)
            result = await gate.check("transfer_funds")
            assert result.decision == GateDecision.approved
            await store.close()
        asyncio.run(_test())

    def test_enabled_property(self) -> None:
        gate = AutonomyGate(enabled=False)
        assert gate.enabled is False
        gate2 = AutonomyGate(enabled=True)
        assert gate2.enabled is True


# =====================================================================
# Models & enums
# =====================================================================

class TestModels:
    """Model and enum validation."""

    def test_risk_level_values(self) -> None:
        assert list(RiskLevel) == [
            RiskLevel.none, RiskLevel.low, RiskLevel.medium,
            RiskLevel.high, RiskLevel.critical,
        ]

    def test_action_category_values(self) -> None:
        assert len(ActionCategory) == 6

    def test_gate_decision_values(self) -> None:
        assert GateDecision.approved.value == "approved"
        assert GateDecision.rejected.value == "rejected"
        assert GateDecision.ask_user.value == "ask_user"
        assert GateDecision.timed_out.value == "timed_out"

    def test_trust_entry_defaults(self) -> None:
        entry = TrustEntry(category="test")
        assert entry.trust_level == 0.2
        assert entry.approved_count == 0
        assert entry.rejected_count == 0

    def test_audit_entry_has_id(self) -> None:
        entry = AuditEntry(
            tool_name="test",
            risk="low",
            category="system",
            trust_level=0.5,
            decision="approved",
        )
        assert entry.id
        assert entry.timestamp > 0

    def test_gate_result_fields(self) -> None:
        result = GateResult(
            decision=GateDecision.approved,
            classification=ActionClassification(
                risk=RiskLevel.none,
                reversibility=Reversibility.reversible,
                category=ActionCategory.read_only,
            ),
            trust_level=1.0,
            reason="test",
        )
        assert result.decision == GateDecision.approved
        assert result.trust_level == 1.0

    def test_risk_order_constants(self) -> None:
        assert _RISK_ORDER[RiskLevel.none] < _RISK_ORDER[RiskLevel.low]
        assert _RISK_ORDER[RiskLevel.low] < _RISK_ORDER[RiskLevel.medium]
        assert _RISK_ORDER[RiskLevel.medium] < _RISK_ORDER[RiskLevel.high]
        assert _RISK_ORDER[RiskLevel.high] < _RISK_ORDER[RiskLevel.critical]


# =====================================================================
# Config integration
# =====================================================================

class TestConfigIntegration:
    """AutonomyConfig integrates with the config system."""

    def test_autonomy_config_defaults(self) -> None:
        cfg = AutonomyConfig()
        assert cfg.enabled is True
        assert cfg.approval_timeout == 300
        assert cfg.trust_decay_days == 30
        assert cfg.emergency_categories == ["financial", "destructive"]

    def test_config_has_autonomy_section(self) -> None:
        config = Config()
        assert hasattr(config, "autonomy")
        assert isinstance(config.autonomy, AutonomyConfig)

    def test_approval_request_event(self) -> None:
        event = ApprovalRequest(
            source="test",
            request_id="req-1",
            tool_name="rm",
            risk_level="critical",
            category="destructive",
            reason="test reason",
        )
        assert event.event_type == "approval_request"
        assert event.request_id == "req-1"
        assert event.tool_name == "rm"


# =====================================================================
# Tool name classification heuristics
# =====================================================================

class TestToolNameHeuristics:
    """Tool names are classified by keyword heuristics."""

    def test_get_tools_are_read_only(self) -> None:
        gate = AutonomyGate()
        for name in ["get_user", "list_items", "search_records", "find_file"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.read_only, f"{name} should be read_only"

    def test_send_tools_are_communication(self) -> None:
        gate = AutonomyGate()
        for name in ["send_message", "post_reply", "notify_user"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.communication, f"{name} should be communication"

    def test_financial_tools_detected(self) -> None:
        gate = AutonomyGate()
        for name in ["transfer_money", "buy_stock", "pay_invoice"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.financial, f"{name} should be financial"

    def test_destructive_tools_detected(self) -> None:
        gate = AutonomyGate()
        for name in ["delete_user", "remove_file", "destroy_session", "drop_table"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.destructive, f"{name} should be destructive"

    def test_creative_tools_detected(self) -> None:
        gate = AutonomyGate()
        for name in ["create_project", "write_file", "generate_report", "add_record"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.creative, f"{name} should be creative"

    def test_unknown_tools_are_system(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("custom_thing")
        assert c.category == ActionCategory.system


# =====================================================================
# Module exports
# =====================================================================

class TestModuleExports:
    """Module exports are correct."""

    def test_tools_init_exports(self) -> None:
        from evion.tools import (
            ActionCategory,
            ActionClassification,
            AuditEntry,
            AutonomyGate,
            GateDecision,
            GateResult,
            Reversibility,
            RiskLevel,
            TrustEntry,
        )
        # Verify types are importable
        assert AutonomyGate is not None
        assert RiskLevel is not None

    def test_autonomy_module_all(self) -> None:
        from evion.tools import autonomy
        assert "AutonomyGate" in autonomy.__all__
        assert "RiskLevel" in autonomy.__all__
        assert "GateDecision" in autonomy.__all__

    def test_kv_namespace_constants(self) -> None:
        assert _KV_NAMESPACE == "autonomy_trust"
        assert _AUDIT_NAMESPACE == "autonomy_audit"


# =====================================================================
# Runtime integration
# =====================================================================

class TestRuntimeIntegration:
    """Runtime wires the autonomy gate correctly."""

    def test_runtime_has_autonomy_gate_property(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        assert hasattr(type(r), "autonomy_gate")
        assert isinstance(type(r).autonomy_gate, property)

    def test_runtime_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        r = Runtime()
        with pytest.raises(RuntimeError, match="autonomy gate"):
            _ = r.autonomy_gate

    def test_loop_accepts_autonomy_gate_param(self) -> None:
        """EvionAgent constructor accepts autonomy_gate parameter."""
        import inspect
        from evion.agent.loop import EvionAgent
        sig = inspect.signature(EvionAgent.__init__)
        assert "autonomy_gate" in sig.parameters


# =====================================================================
# Helpers
# =====================================================================

class TestHelpers:
    """Helper method tests."""

    def test_summarize_params_empty(self) -> None:
        assert AutonomyGate._summarize_params({}) == ""

    def test_summarize_params_truncates(self) -> None:
        params = {"key": "x" * 200}
        summary = AutonomyGate._summarize_params(params)
        assert len(summary) <= 200 + 3  # +3 for "..."

    def test_summarize_params_multiple(self) -> None:
        params = {"a": 1, "b": "hello"}
        summary = AutonomyGate._summarize_params(params)
        assert "a=1" in summary
        assert "b=hello" in summary

    def test_bump_risk(self) -> None:
        assert AutonomyGate._bump_risk(RiskLevel.none) == RiskLevel.low
        assert AutonomyGate._bump_risk(RiskLevel.low) == RiskLevel.medium
        assert AutonomyGate._bump_risk(RiskLevel.medium) == RiskLevel.high
        assert AutonomyGate._bump_risk(RiskLevel.high) == RiskLevel.critical
        assert AutonomyGate._bump_risk(RiskLevel.critical) == RiskLevel.critical
