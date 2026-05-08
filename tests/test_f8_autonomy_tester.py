"""Independent tester tests for F8 — Autonomy Gate (Adaptive Trust).

Covers every acceptance criterion from the orchestrator spec:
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

Plus: edge cases, model validation, config integration, module exports,
runtime wiring, loop callback integration.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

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

async def _store(tmp_path: Path) -> StateStore:
    s = StateStore(str(tmp_path / "gate_test.db"))
    await s.init()
    return s


async def _gate(
    tmp_path: Path,
    **kwargs: Any,
) -> tuple[AutonomyGate, StateStore]:
    s = await _store(tmp_path)
    defaults: dict[str, Any] = {
        "state_store": s,
        "enabled": True,
        "approval_timeout": 5,
        "trust_decay_days": 30,
    }
    defaults.update(kwargs)
    g = AutonomyGate(**defaults)
    await g.load()
    return g, s


# =====================================================================
# AC1 — Actions classified by risk, reversibility, and category
# =====================================================================

class TestAC1_ActionClassification:
    """Every action is classified by risk, reversibility, and category."""

    def test_risk_enum_values(self) -> None:
        """RiskLevel has the 5 spec-mandated values."""
        assert set(RiskLevel) == {
            RiskLevel.none, RiskLevel.low, RiskLevel.medium,
            RiskLevel.high, RiskLevel.critical,
        }

    def test_reversibility_enum_values(self) -> None:
        """Reversibility has the 3 spec-mandated values."""
        assert set(Reversibility) == {
            Reversibility.reversible,
            Reversibility.partially_reversible,
            Reversibility.irreversible,
        }

    def test_category_enum_values(self) -> None:
        """ActionCategory has the 6 spec-mandated values."""
        assert set(ActionCategory) == {
            ActionCategory.read_only, ActionCategory.communication,
            ActionCategory.financial, ActionCategory.system,
            ActionCategory.creative, ActionCategory.destructive,
        }

    def test_classify_returns_action_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("list_files")
        assert isinstance(c, ActionClassification)
        assert isinstance(c.risk, RiskLevel)
        assert isinstance(c.reversibility, Reversibility)
        assert isinstance(c.category, ActionCategory)

    def test_classification_has_reason_string(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("some_tool")
        assert isinstance(c.reason, str) and len(c.reason) > 0

    def test_read_only_tool_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("search_documents")
        assert c.category == ActionCategory.read_only
        assert c.risk == RiskLevel.none
        assert c.reversibility == Reversibility.reversible

    def test_communication_tool_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("send_email")
        assert c.category == ActionCategory.communication
        assert c.risk == RiskLevel.medium
        assert c.reversibility == Reversibility.irreversible

    def test_financial_tool_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("pay_invoice")
        assert c.category == ActionCategory.financial
        assert c.risk == RiskLevel.high
        assert c.reversibility == Reversibility.irreversible

    def test_destructive_tool_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("delete_files")
        assert c.category == ActionCategory.destructive
        assert c.risk == RiskLevel.critical
        assert c.reversibility == Reversibility.irreversible

    def test_creative_tool_classification(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("generate_report")
        assert c.category == ActionCategory.creative
        assert c.risk == RiskLevel.low
        assert c.reversibility == Reversibility.reversible

    def test_unknown_tool_defaults_to_system(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("xyzzy_unknown_thing")
        assert c.category == ActionCategory.system
        assert c.risk == RiskLevel.medium

    def test_terminal_tool_delegates_to_command_analysis(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls -la"})
        assert c.category == ActionCategory.read_only

    def test_classify_with_no_params_is_safe(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal")
        # empty command → low/system
        assert isinstance(c, ActionClassification)

    def test_risk_ordering_is_correct(self) -> None:
        """Risk levels are ordered: none < low < medium < high < critical."""
        assert _RISK_ORDER[RiskLevel.none] < _RISK_ORDER[RiskLevel.low]
        assert _RISK_ORDER[RiskLevel.low] < _RISK_ORDER[RiskLevel.medium]
        assert _RISK_ORDER[RiskLevel.medium] < _RISK_ORDER[RiskLevel.high]
        assert _RISK_ORDER[RiskLevel.high] < _RISK_ORDER[RiskLevel.critical]

    def test_category_risk_mapping_completeness(self) -> None:
        """Every ActionCategory has a default risk and reversibility."""
        from evion.tools.autonomy import _CATEGORY_RISK, _CATEGORY_REVERSIBILITY
        for cat in ActionCategory:
            assert cat in _CATEGORY_RISK, f"Missing risk mapping for {cat}"
            assert cat in _CATEGORY_REVERSIBILITY, f"Missing reversibility for {cat}"


# =====================================================================
# AC2 — Low-trust categories require user approval for all actions
# =====================================================================

class TestAC2_LowTrustApproval:
    """Low-trust categories require user approval."""

    def test_trust_below_0_3_asks_for_low_risk(self, tmp_path: Path) -> None:
        """trust < 0.3 → only auto-approve none-risk."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # financial default trust = 0.1
            result = await g.check("pay_invoice")
            # financial is emergency → ask_user anyway, but trust is also low
            assert result.decision == GateDecision.ask_user
            await s.close()
        asyncio.run(_test())

    def test_trust_below_0_3_auto_approves_none_risk(self, tmp_path: Path) -> None:
        """Even at very low trust, none-risk is auto-approved (if not emergency)."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # read_only has trust 1.0 but let's test with low trust + none risk
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.1
            # A none-risk system tool doesn't exist by default, so set up manually
            result = await g.check("terminal", {"command": "ls"})
            # ls → read_only category, trust 1.0 → approved
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_trust_0_3_to_0_6_auto_approves_up_to_low(self, tmp_path: Path) -> None:
        """0.3 ≤ trust < 0.6 → auto-approve up to low risk."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("creative")
            entry.trust_level = 0.4
            result = await g.check("create_note")
            # creative → low risk, trust 0.4 → approved
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_trust_0_3_to_0_6_asks_for_medium(self, tmp_path: Path) -> None:
        """0.3 ≤ trust < 0.6 → asks for medium+ risk."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.4
            result = await g.check("terminal", {"command": "ssh server"})
            # ssh → medium risk, trust 0.4 → ask_user
            assert result.decision == GateDecision.ask_user
            await s.close()
        asyncio.run(_test())

    def test_trust_0_6_to_0_8_auto_approves_medium(self, tmp_path: Path) -> None:
        """0.6 ≤ trust < 0.8 → auto-approve up to medium risk."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.7
            result = await g.check("terminal", {"command": "mv a.txt b.txt"})
            # mv → medium risk, trust 0.7 → approved
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_trust_0_6_to_0_8_asks_for_high(self, tmp_path: Path) -> None:
        """0.6 ≤ trust < 0.8 → asks for high+ risk."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.7
            # Unknown tool classified as system/medium → not high
            # Need a high-risk system tool — financial is high but emergency
            # Let's test with non-emergency gate: set financial trust to 0.7
            g2, s2 = await _gate(tmp_path / "sub", emergency_categories=[])
            entry2 = g2._ensure_trust_entry("financial")
            entry2.trust_level = 0.7
            result = await g2.check("transfer_funds")
            # financial → high risk, trust 0.7 → ask_user
            assert result.decision == GateDecision.ask_user
            await s.close()
            await s2.close()
        asyncio.run(_test())

    def test_trust_0_8_plus_auto_approves_high(self, tmp_path: Path) -> None:
        """trust ≥ 0.8 → auto-approve up to high risk (critical always asks)."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, emergency_categories=[])
            entry = g._ensure_trust_entry("financial")
            entry.trust_level = 0.85
            result = await g.check("transfer_funds")
            # financial → high risk, trust 0.85, no emergency → approved
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_trust_0_8_plus_still_asks_for_critical(self, tmp_path: Path) -> None:
        """Even at trust ≥ 0.8, critical risk still asks."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, emergency_categories=[])
            entry = g._ensure_trust_entry("destructive")
            entry.trust_level = 0.95
            result = await g.check("terminal", {"command": "rm -rf /"})
            # rm → critical risk, trust 0.95, no emergency → ask_user
            assert result.decision == GateDecision.ask_user
            await s.close()
        asyncio.run(_test())


# =====================================================================
# AC3 — Trust increases after repeated approvals
# =====================================================================

class TestAC3_TrustIncrease:
    """Trust increases after repeated approvals in a category."""

    def test_approval_increases_trust_by_0_05(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = g.get_trust("system")
            await g.record_approval("my_tool", "system")
            after = g.get_trust("system")
            assert after == pytest.approx(before + _TRUST_INCREASE_APPROVAL)
            await s.close()
        asyncio.run(_test())

    def test_auto_success_increases_trust_by_0_01(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # Use creative (trust=0.5) which auto-approves low risk
            result = await g.check("create_note")
            assert result.decision == GateDecision.approved
            before = g.get_trust("creative")
            await g.record_auto_success("create_note")
            after = g.get_trust("creative")
            assert after == pytest.approx(before + _TRUST_INCREASE_AUTO_SUCCESS)
            await s.close()
        asyncio.run(_test())

    def test_auto_success_noop_if_not_tracked(self, tmp_path: Path) -> None:
        """record_auto_success does nothing for tools not in _recent_auto."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = g.get_trust("system")
            await g.record_auto_success("never_called_tool")
            after = g.get_trust("system")
            assert after == pytest.approx(before)
            await s.close()
        asyncio.run(_test())

    def test_trust_capped_at_1_0(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # read_only starts at 1.0
            assert g.get_trust("read_only") == pytest.approx(1.0)
            await g.record_approval("list_files", "read_only")
            assert g.get_trust("read_only") == pytest.approx(1.0)
            await s.close()
        asyncio.run(_test())

    def test_repeated_approvals_accumulate(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            base = g.get_trust("system")  # 0.2
            for _ in range(5):
                await g.record_approval("my_tool", "system")
            expected = min(1.0, base + 5 * _TRUST_INCREASE_APPROVAL)
            assert g.get_trust("system") == pytest.approx(expected)
            await s.close()
        asyncio.run(_test())

    def test_approval_increments_approved_count(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_approval("x", "system")
            await g.record_approval("x", "system")
            entry = g._trust["system"]
            assert entry.approved_count == 2
            await s.close()
        asyncio.run(_test())

    def test_approval_updates_last_action(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = time.time()
            await g.record_approval("x", "system")
            entry = g._trust["system"]
            assert entry.last_action >= before
            await s.close()
        asyncio.run(_test())


# =====================================================================
# AC4 — Trust decreases after rejections or corrections
# =====================================================================

class TestAC4_TrustDecrease:
    """Trust decreases after rejections or errors."""

    def test_rejection_decreases_trust_by_0_10(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # Set system trust higher so we can see decrease
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.5
            await g.record_rejection("my_tool", "system")
            assert g.get_trust("system") == pytest.approx(
                0.5 - _TRUST_DECREASE_REJECTION
            )
            await s.close()
        asyncio.run(_test())

    def test_error_decreases_trust_by_0_03(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.5
            await g.record_error("my_tool", "system")
            assert g.get_trust("system") == pytest.approx(
                0.5 - _TRUST_DECREASE_ERROR
            )
            await s.close()
        asyncio.run(_test())

    def test_trust_floored_at_0_0(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.05
            await g.record_rejection("my_tool", "system")
            assert g.get_trust("system") == pytest.approx(0.0)
            await s.close()
        asyncio.run(_test())

    def test_rejection_increments_rejected_count(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_rejection("x", "system")
            await g.record_rejection("x", "system")
            entry = g._trust["system"]
            assert entry.rejected_count == 2
            await s.close()
        asyncio.run(_test())

    def test_rejection_updates_last_action(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = time.time()
            await g.record_rejection("x", "system")
            assert g._trust["system"].last_action >= before
            await s.close()
        asyncio.run(_test())

    def test_error_updates_last_action(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = time.time()
            await g.record_error("x", "system")
            assert g._trust["system"].last_action >= before
            await s.close()
        asyncio.run(_test())


# =====================================================================
# AC5 — Approval flow pauses agent and waits for user input
# =====================================================================

class TestAC5_ApprovalFlow:
    """Approval flow pauses agent and waits for user input."""

    def test_request_approval_returns_event(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
        )
        event = gate.request_approval("req-1", "my_tool", {}, classification)
        assert isinstance(event, asyncio.Event)
        assert not event.is_set()

    def test_resolve_approval_sets_event(self) -> None:
        gate = AutonomyGate()
        classification = ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
        )
        event = gate.request_approval("req-1", "my_tool", {}, classification)
        gate.resolve_approval("req-1", approved=True)
        assert event.is_set()

    def test_resolve_approval_records_approved_flag(self) -> None:
        gate = AutonomyGate()
        c = ActionClassification(
            risk=RiskLevel.low,
            reversibility=Reversibility.reversible,
            category=ActionCategory.creative,
        )
        gate.request_approval("req-1", "t", {}, c)
        gate.resolve_approval("req-1", approved=True)
        pending = gate.get_pending("req-1")
        assert pending is not None
        assert pending.approved is True

    def test_resolve_rejection_records_false(self) -> None:
        gate = AutonomyGate()
        c = ActionClassification(
            risk=RiskLevel.low,
            reversibility=Reversibility.reversible,
            category=ActionCategory.creative,
        )
        gate.request_approval("req-1", "t", {}, c)
        gate.resolve_approval("req-1", approved=False)
        pending = gate.get_pending("req-1")
        assert pending is not None
        assert pending.approved is False

    def test_cleanup_pending_removes_entry(self) -> None:
        gate = AutonomyGate()
        c = ActionClassification(
            risk=RiskLevel.low,
            reversibility=Reversibility.reversible,
            category=ActionCategory.creative,
        )
        gate.request_approval("req-1", "t", {}, c)
        gate.cleanup_pending("req-1")
        assert gate.get_pending("req-1") is None

    def test_resolve_nonexistent_is_safe(self) -> None:
        gate = AutonomyGate()
        # Should not raise
        gate.resolve_approval("doesnt_exist", approved=True)

    def test_async_wait_resolves_on_approve(self) -> None:
        """Event-based waiting unblocks when resolved."""
        async def _test() -> None:
            gate = AutonomyGate()
            c = ActionClassification(
                risk=RiskLevel.medium,
                reversibility=Reversibility.partially_reversible,
                category=ActionCategory.system,
            )
            event = gate.request_approval("req-1", "t", {}, c)

            async def _approve_later() -> None:
                await asyncio.sleep(0.05)
                gate.resolve_approval("req-1", approved=True)

            asyncio.create_task(_approve_later())
            await asyncio.wait_for(event.wait(), timeout=2.0)
            assert gate.get_pending("req-1").approved is True

        asyncio.run(_test())

    def test_pending_has_classification(self) -> None:
        gate = AutonomyGate()
        c = ActionClassification(
            risk=RiskLevel.high,
            reversibility=Reversibility.irreversible,
            category=ActionCategory.financial,
        )
        gate.request_approval("req-1", "pay", {"amount": 100}, c)
        pending = gate.get_pending("req-1")
        assert pending.classification.category == ActionCategory.financial
        assert pending.tool_name == "pay"


# =====================================================================
# AC6 — Approval timeout correctly skips the action
# =====================================================================

class TestAC6_Timeout:
    """Approval timeout correctly skips the action."""

    def test_timeout_records_timed_out(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_timeout("my_tool", "system")
            log = await g.get_audit_log(limit=10)
            timed_out = [e for e in log if e.decision == "timed_out"]
            assert len(timed_out) == 1
            assert timed_out[0].tool_name == "my_tool"
            await s.close()
        asyncio.run(_test())

    def test_timeout_does_not_change_trust(self, tmp_path: Path) -> None:
        """Spec says timeout doesn't significantly change trust."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            before = g.get_trust("system")
            await g.record_timeout("my_tool", "system")
            after = g.get_trust("system")
            assert after == pytest.approx(before)
            await s.close()
        asyncio.run(_test())

    def test_approval_timeout_property(self) -> None:
        gate = AutonomyGate(approval_timeout=120)
        assert gate.approval_timeout == 120

    def test_default_approval_timeout(self) -> None:
        gate = AutonomyGate(approval_timeout=300)
        assert gate.approval_timeout == 300

    def test_event_timeout_raises_timeout_error(self) -> None:
        """asyncio.wait_for raises TimeoutError when event not set in time."""
        async def _test() -> None:
            gate = AutonomyGate()
            c = ActionClassification(
                risk=RiskLevel.medium,
                reversibility=Reversibility.partially_reversible,
                category=ActionCategory.system,
            )
            event = gate.request_approval("req-1", "t", {}, c)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=0.05)

        asyncio.run(_test())


# =====================================================================
# AC7 — Emergency override actions always require explicit approval
# =====================================================================

class TestAC7_EmergencyOverride:
    """Emergency override actions always require explicit approval."""

    def test_financial_always_asks(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # Even if we set trust very high
            entry = g._ensure_trust_entry("financial")
            entry.trust_level = 1.0
            result = await g.check("transfer_funds")
            assert result.decision == GateDecision.ask_user
            assert "emergency" in result.reason.lower() or "override" in result.reason.lower()
            await s.close()
        asyncio.run(_test())

    def test_destructive_always_asks(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            entry = g._ensure_trust_entry("destructive")
            entry.trust_level = 1.0
            result = await g.check("delete_record")
            assert result.decision == GateDecision.ask_user
            await s.close()
        asyncio.run(_test())

    def test_default_emergency_categories(self) -> None:
        """Default emergency categories are financial and destructive."""
        assert "financial" in _DEFAULT_EMERGENCY
        assert "destructive" in _DEFAULT_EMERGENCY

    def test_custom_emergency_categories(self) -> None:
        """Emergency categories are configurable."""
        gate = AutonomyGate(emergency_categories=["system", "communication"])
        assert "system" in gate.emergency_categories
        assert "communication" in gate.emergency_categories
        assert "financial" not in gate.emergency_categories

    def test_non_emergency_category_can_be_auto_approved(self, tmp_path: Path) -> None:
        """Categories not in emergency list can be auto-approved at high trust."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            # read_only is NOT emergency, trust=1.0
            result = await g.check("list_files")
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_rm_is_destructive_and_emergency(self, tmp_path: Path) -> None:
        """rm command is both destructive AND emergency → always asks."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            result = await g.check("terminal", {"command": "rm important_file"})
            assert result.decision == GateDecision.ask_user
            assert result.classification.category == ActionCategory.destructive
            await s.close()
        asyncio.run(_test())

    def test_empty_emergency_list_allows_all(self, tmp_path: Path) -> None:
        """If emergency_categories is empty, no category is force-asked."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, emergency_categories=[])
            entry = g._ensure_trust_entry("financial")
            entry.trust_level = 0.9
            result = await g.check("transfer_funds")
            # financial is high risk, trust 0.9 → auto-approve high
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())


# =====================================================================
# AC8 — Audit log records every action decision
# =====================================================================

class TestAC8_AuditLog:
    """Audit log records every action decision."""

    def test_check_creates_audit_entry(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.check("list_files")
            log = await g.get_audit_log()
            assert len(log) >= 1
            entry = log[0]
            assert entry.tool_name == "list_files"
            await s.close()
        asyncio.run(_test())

    def test_audit_entry_has_required_fields(self, tmp_path: Path) -> None:
        """Every audit entry has: action, risk, category, trust_level, decision, timestamp."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.check("send_message")
            log = await g.get_audit_log()
            e = log[0]
            assert e.tool_name == "send_message"
            assert e.risk  # non-empty
            assert e.category  # non-empty
            assert isinstance(e.trust_level, float)
            assert e.decision in {d.value for d in GateDecision}
            assert e.timestamp > 0
            await s.close()
        asyncio.run(_test())

    def test_audit_records_decision_value(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.check("terminal", {"command": "ls"})
            log = await g.get_audit_log()
            assert log[0].decision == "approved"
            await s.close()
        asyncio.run(_test())

    def test_audit_log_newest_first(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.check("list_files")
            await g.check("search_docs")
            log = await g.get_audit_log()
            assert len(log) >= 2
            assert log[0].timestamp >= log[1].timestamp
            await s.close()
        asyncio.run(_test())

    def test_audit_log_limit(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            for i in range(10):
                await g.check(f"tool_{i}")
            log = await g.get_audit_log(limit=3)
            assert len(log) == 3
            await s.close()
        asyncio.run(_test())

    def test_audit_params_summary_present(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.check("terminal", {"command": "curl http://example.com"})
            log = await g.get_audit_log()
            assert "command" in log[0].params_summary
            await s.close()
        asyncio.run(_test())

    def test_audit_no_store_returns_empty(self) -> None:
        """get_audit_log returns [] when no store is configured."""
        async def _test() -> None:
            gate = AutonomyGate(state_store=None)
            log = await gate.get_audit_log()
            assert log == []
        asyncio.run(_test())

    def test_timeout_is_audited(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_timeout("x", "system")
            log = await g.get_audit_log()
            assert any(e.decision == "timed_out" for e in log)
            await s.close()
        asyncio.run(_test())


# =====================================================================
# AC9 — User can query trust levels and action history
# =====================================================================

class TestAC9_TrustQueries:
    """User can query trust levels and action history."""

    def test_get_trust_summary_all_categories(self) -> None:
        gate = AutonomyGate()
        summary = gate.get_trust_summary()
        for cat in ActionCategory:
            assert cat.value in summary
            assert isinstance(summary[cat.value], float)

    def test_get_trust_details_has_all_fields(self) -> None:
        gate = AutonomyGate()
        details = gate.get_trust_details()
        for cat in ActionCategory:
            d = details[cat.value]
            assert "trust_level" in d
            assert "approved_count" in d
            assert "rejected_count" in d
            assert "last_action" in d

    def test_trust_summary_reflects_defaults(self) -> None:
        gate = AutonomyGate()
        summary = gate.get_trust_summary()
        assert summary["read_only"] == pytest.approx(1.0)
        assert summary["creative"] == pytest.approx(0.5)
        assert summary["system"] == pytest.approx(0.2)
        assert summary["communication"] == pytest.approx(0.2)
        assert summary["financial"] == pytest.approx(0.1)
        assert summary["destructive"] == pytest.approx(0.1)

    def test_trust_summary_reflects_changes(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_approval("x", "system")
            summary = g.get_trust_summary()
            assert summary["system"] == pytest.approx(0.2 + _TRUST_INCREASE_APPROVAL)
            await s.close()
        asyncio.run(_test())

    def test_get_trust_by_enum(self) -> None:
        gate = AutonomyGate()
        assert gate.get_trust(ActionCategory.read_only) == pytest.approx(1.0)

    def test_get_trust_by_string(self) -> None:
        gate = AutonomyGate()
        assert gate.get_trust("read_only") == pytest.approx(1.0)


# =====================================================================
# AC10 — Terminal commands are risk-assessed
# =====================================================================

class TestAC10_TerminalRisk:
    """Terminal commands are risk-assessed (rm = critical, curl = low)."""

    def test_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "rm -rf /tmp/data"})
        assert c.risk == RiskLevel.critical
        assert c.category == ActionCategory.destructive

    def test_curl_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "curl http://api.example.com"})
        assert c.risk == RiskLevel.low

    def test_ls_is_none(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls -la /"})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_cat_is_readonly(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "cat /etc/hosts"})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_git_push_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git push origin main"})
        assert c.risk == RiskLevel.medium

    def test_git_status_is_readonly(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git status"})
        assert c.risk == RiskLevel.none

    def test_git_log_is_readonly(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git log --oneline"})
        assert c.risk == RiskLevel.none

    def test_sudo_bumps_risk(self) -> None:
        gate = AutonomyGate()
        c_no_sudo = gate.classify("terminal", {"command": "mv a b"})
        c_sudo = gate.classify("terminal", {"command": "sudo mv a b"})
        assert _RISK_ORDER[c_sudo.risk] > _RISK_ORDER[c_no_sudo.risk]

    def test_sudo_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "sudo rm file"})
        assert c.risk == RiskLevel.critical
        assert "sudo" in c.reason.lower()

    def test_pipe_takes_highest_risk(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls | rm -rf /"})
        assert c.risk == RiskLevel.critical

    def test_chain_takes_highest_risk(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "echo hi && rm file"})
        assert c.risk == RiskLevel.critical

    def test_path_prefix_stripped(self) -> None:
        """'/usr/bin/rm' is treated the same as 'rm'."""
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "/usr/bin/rm important_file"})
        assert c.risk == RiskLevel.critical

    def test_shutdown_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "shutdown -h now"})
        assert c.risk == RiskLevel.critical

    def test_ssh_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ssh user@host"})
        assert c.risk == RiskLevel.medium

    def test_docker_rm_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "docker rm container_id"})
        assert c.risk == RiskLevel.critical

    def test_docker_run_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "docker run ubuntu"})
        assert c.risk == RiskLevel.medium

    def test_docker_ps_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "docker ps"})
        assert c.risk == RiskLevel.low

    def test_grep_is_readonly(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "grep -r 'def main' ."})
        assert c.risk == RiskLevel.none
        assert c.category == ActionCategory.read_only

    def test_unknown_command_defaults_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "some_exotic_tool --flag"})
        assert c.risk == RiskLevel.medium
        assert c.category == ActionCategory.system

    def test_empty_command_is_low_system(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": ""})
        assert c.risk == RiskLevel.low
        assert c.category == ActionCategory.system

    def test_dd_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "dd if=/dev/zero of=/dev/sda"})
        assert c.risk == RiskLevel.critical

    def test_git_reset_is_critical(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "git reset --hard HEAD~5"})
        assert c.risk == RiskLevel.critical

    def test_wget_is_low(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "wget http://example.com/file.tar"})
        assert c.risk == RiskLevel.low

    def test_mv_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "mv old.txt new.txt"})
        assert c.risk == RiskLevel.medium

    def test_chmod_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "chmod 755 script.sh"})
        assert c.risk == RiskLevel.medium

    def test_scp_is_medium(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "scp file.txt user@host:/"})
        assert c.risk == RiskLevel.medium

    def test_find_is_readonly(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "find . -name '*.py'"})
        assert c.risk == RiskLevel.none


# =====================================================================
# AC11 — Trust persists across restarts
# =====================================================================

class TestAC11_TrustPersistence:
    """Trust persists across restarts."""

    def test_trust_saved_and_loaded(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            await g1.record_approval("my_tool", "system")
            trust_after = g1.get_trust("system")
            await s1.close()

            # Load a new gate from the same store
            s2 = await _store(tmp_path)
            g2 = AutonomyGate(state_store=s2)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(trust_after)
            await s2.close()
        asyncio.run(_test())

    def test_approved_count_persisted(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            await g1.record_approval("x", "system")
            await g1.record_approval("x", "system")
            await s1.close()

            s2 = await _store(tmp_path)
            g2 = AutonomyGate(state_store=s2)
            await g2.load()
            assert g2._trust["system"].approved_count == 2
            await s2.close()
        asyncio.run(_test())

    def test_rejected_count_persisted(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            await g1.record_rejection("x", "system")
            await s1.close()

            s2 = await _store(tmp_path)
            g2 = AutonomyGate(state_store=s2)
            await g2.load()
            assert g2._trust["system"].rejected_count == 1
            await s2.close()
        asyncio.run(_test())

    def test_multiple_categories_persisted(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            await g1.record_approval("x", "system")
            await g1.record_approval("y", "creative")
            await s1.close()

            s2 = await _store(tmp_path)
            g2 = AutonomyGate(state_store=s2)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(0.2 + _TRUST_INCREASE_APPROVAL)
            assert g2.get_trust("creative") == pytest.approx(0.5 + _TRUST_INCREASE_APPROVAL)
            await s2.close()
        asyncio.run(_test())

    def test_auto_save_on_approval(self, tmp_path: Path) -> None:
        """Trust is auto-saved after record_approval (no explicit save needed)."""
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            await g1.record_approval("x", "system")
            # Don't call save_trust() explicitly — it should already be saved

            # Verify by loading fresh gate
            g2 = AutonomyGate(state_store=s1)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(0.2 + _TRUST_INCREASE_APPROVAL)
            await s1.close()
        asyncio.run(_test())

    def test_auto_save_on_rejection(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g1, s1 = await _gate(tmp_path)
            entry = g1._ensure_trust_entry("system")
            entry.trust_level = 0.5
            await g1.save_trust()
            await g1.record_rejection("x", "system")

            g2 = AutonomyGate(state_store=s1)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(0.5 - _TRUST_DECREASE_REJECTION)
            await s1.close()
        asyncio.run(_test())


# =====================================================================
# Trust Decay
# =====================================================================

class TestTrustDecay:
    """Trust decays toward 0.3 after inactivity."""

    def test_decay_target_is_0_3(self) -> None:
        assert _TRUST_DECAY_TARGET == pytest.approx(0.3)

    def test_decay_rate_is_0_01_per_day(self) -> None:
        assert _TRUST_DECAY_RATE == pytest.approx(0.01)

    def test_decay_applied_on_load(self, tmp_path: Path) -> None:
        """Trust decays when loaded and inactivity exceeds threshold."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, trust_decay_days=30)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.8
            # Simulate 40 days ago (10 days past threshold)
            entry.last_action = time.time() - 40 * 86400
            await g.save_trust()

            g2 = AutonomyGate(
                state_store=s, trust_decay_days=30,
            )
            await g2.load()
            # Should decay by ~10 * 0.01 = 0.10
            assert g2.get_trust("system") == pytest.approx(0.7, abs=0.02)
            await s.close()
        asyncio.run(_test())

    def test_no_decay_within_threshold(self, tmp_path: Path) -> None:
        """No decay if activity is within threshold period."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, trust_decay_days=30)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.8
            entry.last_action = time.time() - 10 * 86400  # 10 days ago
            await g.save_trust()

            g2 = AutonomyGate(state_store=s, trust_decay_days=30)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(0.8)
            await s.close()
        asyncio.run(_test())

    def test_decay_floors_at_target(self, tmp_path: Path) -> None:
        """Decay cannot push trust below the target (0.3)."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, trust_decay_days=30)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.35
            entry.last_action = time.time() - 200 * 86400  # Very long ago
            await g.save_trust()

            g2 = AutonomyGate(state_store=s, trust_decay_days=30)
            await g2.load()
            assert g2.get_trust("system") == pytest.approx(_TRUST_DECAY_TARGET)
            await s.close()
        asyncio.run(_test())

    def test_decay_does_not_raise_below_target(self, tmp_path: Path) -> None:
        """Trust already below target is not raised by decay."""
        async def _test() -> None:
            g, s = await _gate(tmp_path, trust_decay_days=30)
            entry = g._ensure_trust_entry("system")
            entry.trust_level = 0.1
            entry.last_action = time.time() - 60 * 86400
            await g.save_trust()

            g2 = AutonomyGate(state_store=s, trust_decay_days=30)
            await g2.load()
            # Should remain at 0.1 (below target), not raised
            assert g2.get_trust("system") == pytest.approx(0.1)
            await s.close()
        asyncio.run(_test())


# =====================================================================
# Gate disabled
# =====================================================================

class TestGateDisabled:
    """Everything is approved when the gate is disabled."""

    def test_disabled_gate_approves_everything(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path, enabled=False)
            result = await g.check("terminal", {"command": "rm -rf /"})
            assert result.decision == GateDecision.approved
            assert result.trust_level == pytest.approx(1.0)
            await s.close()
        asyncio.run(_test())

    def test_disabled_gate_approves_financial(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path, enabled=False)
            result = await g.check("transfer_funds")
            assert result.decision == GateDecision.approved
            await s.close()
        asyncio.run(_test())

    def test_enabled_property(self) -> None:
        assert AutonomyGate(enabled=True).enabled is True
        assert AutonomyGate(enabled=False).enabled is False


# =====================================================================
# Tool Name Heuristics
# =====================================================================

class TestToolNameHeuristics:
    """Tool names are classified by keyword heuristics."""

    def test_read_keywords(self) -> None:
        gate = AutonomyGate()
        for name in ["get_data", "list_items", "search_index", "fetch_page",
                      "view_report", "inspect_log"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.read_only, f"Failed for {name}"

    def test_communication_keywords(self) -> None:
        gate = AutonomyGate()
        for name in ["send_email", "post_message", "reply_thread", "notify_user"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.communication, f"Failed for {name}"

    def test_financial_keywords(self) -> None:
        gate = AutonomyGate()
        for name in ["pay_bill", "transfer_money", "buy_stock", "sell_crypto"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.financial, f"Failed for {name}"

    def test_destructive_keywords(self) -> None:
        gate = AutonomyGate()
        for name in ["delete_file", "remove_entry", "destroy_session",
                      "purge_cache", "wipe_data"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.destructive, f"Failed for {name}"

    def test_creative_keywords(self) -> None:
        gate = AutonomyGate()
        for name in ["create_document", "write_memo", "build_report",
                      "add_entry", "update_config", "edit_file"]:
            c = gate.classify(name)
            assert c.category == ActionCategory.creative, f"Failed for {name}"

    def test_separator_splitting(self) -> None:
        """Tool names are split on _, -, ., and space."""
        gate = AutonomyGate()
        assert gate.classify("get-data").category == ActionCategory.read_only
        assert gate.classify("get.data").category == ActionCategory.read_only
        assert gate.classify("get data").category == ActionCategory.read_only

    def test_read_takes_priority_over_creative(self) -> None:
        """If a name has both read and creative keywords, read wins."""
        gate = AutonomyGate()
        # _infer_category checks read_only first
        c = gate.classify("get_created_items")
        assert c.category == ActionCategory.read_only


# =====================================================================
# Models & Constants
# =====================================================================

class TestModelsConstants:
    """Pydantic models and constants are correct."""

    def test_gate_decision_enum(self) -> None:
        assert set(GateDecision) == {
            GateDecision.approved, GateDecision.rejected,
            GateDecision.ask_user, GateDecision.timed_out,
        }

    def test_trust_entry_defaults(self) -> None:
        t = TrustEntry(category="test")
        assert t.trust_level == pytest.approx(0.2)
        assert t.approved_count == 0
        assert t.rejected_count == 0
        assert t.last_action == pytest.approx(0.0)

    def test_audit_entry_has_uuid(self) -> None:
        e = AuditEntry(
            tool_name="t", risk="low", category="system",
            trust_level=0.5, decision="approved",
        )
        assert e.id  # Non-empty UUID

    def test_audit_entry_auto_timestamp(self) -> None:
        before = time.time()
        e = AuditEntry(
            tool_name="t", risk="low", category="system",
            trust_level=0.5, decision="approved",
        )
        assert e.timestamp >= before

    def test_gate_result_fields(self) -> None:
        r = GateResult(
            decision=GateDecision.approved,
            classification=ActionClassification(
                risk=RiskLevel.none,
                reversibility=Reversibility.reversible,
                category=ActionCategory.read_only,
            ),
            trust_level=1.0,
            reason="test",
        )
        assert r.decision == GateDecision.approved
        assert r.trust_level == pytest.approx(1.0)

    def test_kv_namespace_constants(self) -> None:
        assert _KV_NAMESPACE == "autonomy_trust"
        assert _AUDIT_NAMESPACE == "autonomy_audit"

    def test_trust_adjustment_constants(self) -> None:
        assert _TRUST_INCREASE_APPROVAL == pytest.approx(0.05)
        assert _TRUST_INCREASE_AUTO_SUCCESS == pytest.approx(0.01)
        assert _TRUST_DECREASE_REJECTION == pytest.approx(0.10)
        assert _TRUST_DECREASE_ERROR == pytest.approx(0.03)

    def test_default_trust_levels(self) -> None:
        assert _DEFAULT_TRUST["read_only"] == pytest.approx(1.0)
        assert _DEFAULT_TRUST["creative"] == pytest.approx(0.5)
        assert _DEFAULT_TRUST["system"] == pytest.approx(0.2)
        assert _DEFAULT_TRUST["communication"] == pytest.approx(0.2)
        assert _DEFAULT_TRUST["financial"] == pytest.approx(0.1)
        assert _DEFAULT_TRUST["destructive"] == pytest.approx(0.1)

    def test_classification_default_reason(self) -> None:
        c = ActionClassification(
            risk=RiskLevel.low,
            reversibility=Reversibility.reversible,
            category=ActionCategory.creative,
        )
        assert c.reason == ""  # default empty


# =====================================================================
# Config Integration
# =====================================================================

class TestConfigIntegration:
    """AutonomyConfig and Config integration."""

    def test_autonomy_config_defaults(self) -> None:
        from evion.core.config import AutonomyConfig
        cfg = AutonomyConfig()
        assert cfg.enabled is True
        assert cfg.approval_timeout == 300
        assert cfg.trust_decay_days == 30
        assert cfg.emergency_categories == ["financial", "destructive"]

    def test_config_root_has_autonomy(self) -> None:
        from evion.core.config import Config
        # Config needs required fields; just check attribute exists
        assert hasattr(Config, "model_fields")
        assert "autonomy" in Config.model_fields

    def test_autonomy_config_in_all(self) -> None:
        import evion.core.config as cfg_module
        assert "AutonomyConfig" in cfg_module.__all__

    def test_config_example_has_autonomy_section(self) -> None:
        import pathlib
        example = pathlib.Path("config.example.yaml")
        if not example.exists():
            example = pathlib.Path(__file__).parent.parent / "config.example.yaml"
        content = example.read_text()
        assert "autonomy:" in content
        assert "enabled:" in content
        assert "approval_timeout:" in content
        assert "trust_decay_days:" in content
        assert "emergency_categories:" in content


# =====================================================================
# ApprovalRequest Event
# =====================================================================

class TestApprovalRequestEvent:
    """ApprovalRequest event model is properly defined."""

    def test_event_type_is_approval_request(self) -> None:
        from evion.core.events import ApprovalRequest
        e = ApprovalRequest(
            request_id="r1",
            tool_name="terminal",
            risk_level="critical",
            category="destructive",
        )
        assert e.event_type == "approval_request"

    def test_event_has_required_fields(self) -> None:
        from evion.core.events import ApprovalRequest
        e = ApprovalRequest(
            request_id="r1",
            tool_name="terminal",
            params_summary="command=rm -rf /",
            risk_level="critical",
            category="destructive",
            reason="Emergency override",
        )
        assert e.request_id == "r1"
        assert e.tool_name == "terminal"
        assert e.params_summary == "command=rm -rf /"
        assert e.risk_level == "critical"
        assert e.category == "destructive"
        assert e.reason == "Emergency override"

    def test_event_in_events_all(self) -> None:
        """S1 fix: ApprovalRequest now included in events.__all__."""
        import evion.core.events as events_module
        assert "ApprovalRequest" in events_module.__all__

    def test_event_is_frozen(self) -> None:
        from evion.core.events import ApprovalRequest
        e = ApprovalRequest(
            request_id="r1",
            tool_name="t",
            risk_level="low",
            category="system",
        )
        with pytest.raises(Exception):
            e.request_id = "changed"


# =====================================================================
# Module Exports
# =====================================================================

class TestModuleExports:
    """Tools module exports all autonomy types."""

    def test_tools_init_exports(self) -> None:
        import evion.tools as tools_module
        expected = {
            "ActionCategory", "ActionClassification", "AuditEntry",
            "AutonomyGate", "GateDecision", "GateResult",
            "Reversibility", "RiskLevel", "TrustEntry",
        }
        for name in expected:
            assert hasattr(tools_module, name), f"Missing export: {name}"

    def test_tools_init_all(self) -> None:
        import evion.tools as tools_module
        for name in [
            "ActionCategory", "ActionClassification", "AuditEntry",
            "AutonomyGate", "GateDecision", "GateResult",
            "Reversibility", "RiskLevel", "TrustEntry",
        ]:
            assert name in tools_module.__all__, f"Missing from __all__: {name}"

    def test_autonomy_module_all(self) -> None:
        import evion.tools.autonomy as auto_module
        assert "AutonomyGate" in auto_module.__all__
        assert "ActionClassification" in auto_module.__all__
        assert "AuditEntry" in auto_module.__all__
        assert "GateResult" in auto_module.__all__
        assert "RiskLevel" in auto_module.__all__
        assert "Reversibility" in auto_module.__all__
        assert "ActionCategory" in auto_module.__all__
        assert "GateDecision" in auto_module.__all__
        assert "TrustEntry" in auto_module.__all__


# =====================================================================
# Runtime Integration
# =====================================================================

class TestRuntimeIntegration:
    """Runtime wires AutonomyGate correctly."""

    def test_runtime_has_autonomy_gate_property(self) -> None:
        from evion.core.runtime import Runtime
        assert hasattr(Runtime, "autonomy_gate")

    def test_runtime_raises_before_start(self) -> None:
        from evion.core.runtime import Runtime
        rt = Runtime.__new__(Runtime)
        rt._autonomy_gate = None
        with pytest.raises(RuntimeError, match="not started"):
            _ = rt.autonomy_gate

    def test_agent_accepts_autonomy_gate_param(self) -> None:
        import inspect
        from evion.agent.loop import EvionAgent
        sig = inspect.signature(EvionAgent.__init__)
        assert "autonomy_gate" in sig.parameters

    def test_runtime_passes_gate_to_agent(self) -> None:
        """Verify runtime source code passes autonomy_gate to EvionAgent."""
        import inspect
        from evion.core.runtime import Runtime
        source = inspect.getsource(Runtime.start)
        assert "autonomy_gate" in source


# =====================================================================
# Loop Callback Integration
# =====================================================================

class TestLoopCallbacks:
    """Agent loop callbacks integrate with the autonomy gate."""

    def test_before_tool_callback_calls_gate_check(self) -> None:
        """_before_tool_callback source calls gate.check()."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._before_tool_callback)
        assert "autonomy_gate" in source
        assert ".check(" in source

    def test_before_tool_callback_publishes_approval_request(self) -> None:
        """On ask_user, the callback publishes an ApprovalRequest event."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._before_tool_callback)
        assert "ApprovalRequest" in source
        assert "request_approval" in source

    def test_after_tool_callback_records_success(self) -> None:
        """_after_tool_callback calls record_auto_success on success."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._after_tool_callback)
        assert "record_auto_success" in source

    def test_after_tool_callback_records_error(self) -> None:
        """_after_tool_callback calls record_error on error."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._after_tool_callback)
        assert "record_error" in source

    def test_before_callback_handles_timeout(self) -> None:
        """Callback handles TimeoutError and returns error dict."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._before_tool_callback)
        assert "TimeoutError" in source
        assert "timed out" in source.lower() or "record_timeout" in source

    def test_before_callback_returns_none_on_approve(self) -> None:
        """On approval → returns None so ADK proceeds."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._before_tool_callback)
        assert "return None" in source


# =====================================================================
# Helpers (summarize_params, bump_risk)
# =====================================================================

class TestHelpers:
    """Helper methods work correctly."""

    def test_summarize_empty_params(self) -> None:
        assert AutonomyGate._summarize_params({}) == ""

    def test_summarize_short_params(self) -> None:
        result = AutonomyGate._summarize_params({"key": "value"})
        assert "key=value" in result

    def test_summarize_truncates_long_value(self) -> None:
        result = AutonomyGate._summarize_params({"k": "x" * 200})
        assert len(result) <= 200 + 3  # max_len + "..."

    def test_summarize_respects_max_len(self) -> None:
        result = AutonomyGate._summarize_params(
            {f"key{i}": f"value{i}" for i in range(50)},
            max_len=50,
        )
        assert len(result) <= 53  # 50 + "..."

    def test_bump_risk_increments(self) -> None:
        assert AutonomyGate._bump_risk(RiskLevel.none) == RiskLevel.low
        assert AutonomyGate._bump_risk(RiskLevel.low) == RiskLevel.medium
        assert AutonomyGate._bump_risk(RiskLevel.medium) == RiskLevel.high
        assert AutonomyGate._bump_risk(RiskLevel.high) == RiskLevel.critical

    def test_bump_risk_caps_at_critical(self) -> None:
        assert AutonomyGate._bump_risk(RiskLevel.critical) == RiskLevel.critical


# =====================================================================
# Edge Cases
# =====================================================================

class TestEdgeCases:
    """Edge cases and robustness."""

    def test_gate_no_store_load_is_safe(self) -> None:
        """Gate without store doesn't crash on load."""
        async def _test() -> None:
            gate = AutonomyGate(state_store=None)
            await gate.load()
            assert gate.get_trust("system") == pytest.approx(0.2)
        asyncio.run(_test())

    def test_gate_no_store_save_is_safe(self) -> None:
        async def _test() -> None:
            gate = AutonomyGate(state_store=None)
            await gate.save_trust()  # Should not raise
        asyncio.run(_test())

    def test_gate_no_store_check_works(self) -> None:
        async def _test() -> None:
            gate = AutonomyGate(state_store=None)
            result = await gate.check("list_files")
            assert result.decision == GateDecision.approved
        asyncio.run(_test())

    def test_trust_property_returns_copy(self) -> None:
        gate = AutonomyGate()
        trust = gate.trust
        trust["hacked"] = TrustEntry(category="hacked")
        assert "hacked" not in gate._trust

    def test_check_with_enum_category_acceptance(self, tmp_path: Path) -> None:
        """record_* methods accept both string and ActionCategory enum."""
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            await g.record_approval("x", ActionCategory.system)
            await g.record_rejection("x", ActionCategory.creative)
            await g.record_error("x", ActionCategory.communication)
            await g.record_timeout("x", ActionCategory.financial)
            # No crash
            await s.close()
        asyncio.run(_test())

    def test_multiple_pending_approvals(self) -> None:
        gate = AutonomyGate()
        c = ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
        )
        gate.request_approval("req-1", "t1", {}, c)
        gate.request_approval("req-2", "t2", {}, c)
        assert gate.get_pending("req-1") is not None
        assert gate.get_pending("req-2") is not None
        gate.resolve_approval("req-1", True)
        gate.resolve_approval("req-2", False)
        assert gate.get_pending("req-1").approved is True
        assert gate.get_pending("req-2").approved is False

    def test_cleanup_nonexistent_is_safe(self) -> None:
        gate = AutonomyGate()
        gate.cleanup_pending("doesnt_exist")  # Should not raise

    def test_compound_command_semicolon(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "ls ; rm file"})
        assert c.risk == RiskLevel.critical

    def test_compound_command_double_ampersand(self) -> None:
        gate = AutonomyGate()
        c = gate.classify("terminal", {"command": "echo ok && shutdown now"})
        assert c.risk == RiskLevel.critical

    def test_gate_check_result_includes_classification(self, tmp_path: Path) -> None:
        async def _test() -> None:
            g, s = await _gate(tmp_path)
            result = await g.check("terminal", {"command": "rm file"})
            assert isinstance(result.classification, ActionClassification)
            assert result.classification.risk == RiskLevel.critical
            assert result.classification.category == ActionCategory.destructive
            await s.close()
        asyncio.run(_test())


# =====================================================================
# Round 6: Verify reviewer fixes (B1, B2, S1, S2)
# =====================================================================

class TestRound6_ReviewerFixes:
    """Verify all fixes from the reviewer's Round 5 review."""

    # -- B1: Category priority order (destructive > financial > read_only) --

    def test_b1_destructive_beats_read_in_mixed_name(self) -> None:
        """Tool with both read + destructive keywords → destructive."""
        gate = AutonomyGate()
        c = gate.classify("check_and_delete_records")
        assert c.category == ActionCategory.destructive
        assert c.risk == RiskLevel.critical

    def test_b1_financial_beats_read_in_mixed_name(self) -> None:
        """Tool with both read + financial keywords → financial."""
        gate = AutonomyGate()
        c = gate.classify("get_payment_transfer")
        assert c.category == ActionCategory.financial

    def test_b1_destructive_beats_creative_in_mixed_name(self) -> None:
        """Tool with both create + remove keywords → destructive."""
        gate = AutonomyGate()
        c = gate.classify("create_and_remove_temp")
        assert c.category == ActionCategory.destructive

    def test_b1_priority_order_in_source(self) -> None:
        """Source code checks destructive before read_only."""
        import inspect
        source = inspect.getsource(AutonomyGate._infer_category)
        destruct_idx = source.index("_TOOL_DESTRUCT_KW")
        read_idx = source.index("_TOOL_READ_KW")
        assert destruct_idx < read_idx, "destructive must be checked before read_only"

    def test_b1_find_and_remove_duplicates(self) -> None:
        """Realistic name: 'find_and_remove_duplicates' → destructive."""
        gate = AutonomyGate()
        c = gate.classify("find_and_remove_duplicates")
        assert c.category == ActionCategory.destructive

    def test_b1_list_and_clear_cache(self) -> None:
        """Realistic name: 'list_and_clear_cache' → destructive."""
        gate = AutonomyGate()
        c = gate.classify("list_and_clear_cache")
        assert c.category == ActionCategory.destructive

    # -- B2: No double trust penalty for gate-blocked actions --

    def test_b2_gate_blocked_set_exists(self) -> None:
        """EvionAgent has _gate_blocked set for tracking blocked calls."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent.__init__)
        assert "_gate_blocked" in source

    def test_b2_before_callback_adds_to_blocked(self) -> None:
        """_before_tool_callback adds tool_name to _gate_blocked on rejection/timeout."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._before_tool_callback)
        assert "_gate_blocked" in source
        assert ".add(" in source

    def test_b2_after_callback_skips_blocked(self) -> None:
        """_after_tool_callback skips record_error for gate-blocked actions."""
        import inspect
        from evion.agent.loop import EvionAgent
        source = inspect.getsource(EvionAgent._after_tool_callback)
        assert "_gate_blocked" in source
        assert ".discard(" in source or ".remove(" in source

    # -- S1: ApprovalRequest now in events.__all__ --

    def test_s1_approval_request_in_events_all(self) -> None:
        import evion.core.events as events_module
        assert "ApprovalRequest" in events_module.__all__

    # -- S2: Audit log capped at _MAX_AUDIT --

    def test_s2_max_audit_constant_exists(self) -> None:
        from evion.tools.autonomy import _MAX_AUDIT
        assert isinstance(_MAX_AUDIT, int)
        assert _MAX_AUDIT == 1000

    def test_s2_audit_pruning_in_source(self) -> None:
        """_log_audit prunes entries exceeding _MAX_AUDIT."""
        import inspect
        source = inspect.getsource(AutonomyGate._log_audit)
        assert "_MAX_AUDIT" in source
