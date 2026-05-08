"""Autonomy gate — adaptive trust system for agent action control.

Controls which actions the agent can take autonomously versus which
require human approval.  Every tool call is classified by *risk*,
*reversibility*, and *category*, then checked against per-category
trust thresholds to decide.

Trust evolves over time: user approvals raise it, rejections and
errors lower it.  Emergency-override categories (``financial``,
``destructive``) always require explicit approval regardless of trust.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from enum import Enum
from typing import Any

import structlog
from pydantic import BaseModel, Field

__all__ = [
    "AutonomyGate",
    "ActionClassification",
    "ActionCategory",
    "RiskLevel",
    "Reversibility",
    "GateDecision",
    "GateResult",
    "TrustEntry",
    "AuditEntry",
]

logger = structlog.get_logger("evion.tools.autonomy")


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class RiskLevel(str, Enum):
    """Ordered risk levels from safest to most dangerous."""

    none = "none"
    low = "low"
    medium = "medium"
    high = "high"
    critical = "critical"


class Reversibility(str, Enum):
    """How reversible an action is."""

    reversible = "reversible"
    partially_reversible = "partially_reversible"
    irreversible = "irreversible"


class ActionCategory(str, Enum):
    """Broad action category for trust bucketing."""

    read_only = "read_only"
    communication = "communication"
    financial = "financial"
    system = "system"
    creative = "creative"
    destructive = "destructive"


class GateDecision(str, Enum):
    """Outcome of an autonomy gate check."""

    approved = "approved"
    rejected = "rejected"
    ask_user = "ask_user"
    timed_out = "timed_out"


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class ActionClassification(BaseModel):
    """Classification of a single tool call."""

    risk: RiskLevel = Field(description="Risk level of the action")
    reversibility: Reversibility = Field(description="How reversible the action is")
    category: ActionCategory = Field(description="Action category")
    reason: str = Field(default="", description="Classification rationale")


class TrustEntry(BaseModel):
    """Per-category trust state, persisted across restarts."""

    category: str = Field(description="Action category name")
    trust_level: float = Field(default=0.2, description="Trust 0.0 – 1.0")
    approved_count: int = Field(default=0, description="Cumulative user approvals")
    rejected_count: int = Field(default=0, description="Cumulative user rejections")
    last_action: float = Field(default=0.0, description="Epoch of last action in category")


class AuditEntry(BaseModel):
    """Single entry in the action audit log."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    tool_name: str = Field(description="Tool that was checked")
    params_summary: str = Field(default="", description="Truncated params")
    risk: str = Field(description="Risk level value")
    category: str = Field(description="Category value")
    trust_level: float = Field(description="Trust at decision time")
    decision: str = Field(description="Gate decision value")
    reason: str = Field(default="", description="Decision rationale")
    timestamp: float = Field(default_factory=time.time)


class GateResult(BaseModel):
    """Result returned by ``AutonomyGate.check()``."""

    decision: GateDecision = Field(description="Gate decision")
    classification: ActionClassification = Field(description="How the action was classified")
    trust_level: float = Field(description="Trust level at decision time")
    reason: str = Field(default="", description="Human-readable explanation")


# ---------------------------------------------------------------------------
# Constants (exported for tests)
# ---------------------------------------------------------------------------

_KV_NAMESPACE = "autonomy_trust"
_AUDIT_NAMESPACE = "autonomy_audit"
_MAX_AUDIT = 1000  # cap audit entries; oldest pruned on write

# Trust adjustment amounts
_TRUST_INCREASE_APPROVAL = 0.05
_TRUST_INCREASE_AUTO_SUCCESS = 0.01
_TRUST_DECREASE_REJECTION = 0.10
_TRUST_DECREASE_ERROR = 0.03

# Default trust per category
_DEFAULT_TRUST: dict[str, float] = {
    ActionCategory.read_only.value: 1.0,
    ActionCategory.creative.value: 0.5,
    ActionCategory.system.value: 0.2,
    ActionCategory.communication.value: 0.2,
    ActionCategory.financial.value: 0.1,
    ActionCategory.destructive.value: 0.1,
}

_TRUST_DECAY_TARGET = 0.3
_TRUST_DECAY_RATE = 0.01  # per day past threshold

# Risk ordering (numeric, higher = riskier)
_RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.none: 0,
    RiskLevel.low: 1,
    RiskLevel.medium: 2,
    RiskLevel.high: 3,
    RiskLevel.critical: 4,
}

# Category → default risk / reversibility
_CATEGORY_RISK: dict[ActionCategory, RiskLevel] = {
    ActionCategory.read_only: RiskLevel.none,
    ActionCategory.creative: RiskLevel.low,
    ActionCategory.communication: RiskLevel.medium,
    ActionCategory.system: RiskLevel.medium,
    ActionCategory.financial: RiskLevel.high,
    ActionCategory.destructive: RiskLevel.critical,
}

_CATEGORY_REVERSIBILITY: dict[ActionCategory, Reversibility] = {
    ActionCategory.read_only: Reversibility.reversible,
    ActionCategory.creative: Reversibility.reversible,
    ActionCategory.communication: Reversibility.irreversible,
    ActionCategory.system: Reversibility.partially_reversible,
    ActionCategory.financial: Reversibility.irreversible,
    ActionCategory.destructive: Reversibility.irreversible,
}

# Emergency categories (never auto-approved)
_DEFAULT_EMERGENCY: frozenset[str] = frozenset({
    ActionCategory.financial.value,
    ActionCategory.destructive.value,
})


# ---------------------------------------------------------------------------
# Terminal command patterns
# ---------------------------------------------------------------------------

# Critical: destructive / irreversible system operations
_TERMINAL_CRITICAL: frozenset[str] = frozenset({
    "rm", "rmdir", "del", "erase", "format", "mkfs",
    "dd", "shred", "wipe",
    "shutdown", "reboot", "halt", "poweroff", "init",
    "fdisk", "parted", "diskpart",
})

# Medium: state-changing but typically recoverable
_TERMINAL_MEDIUM: frozenset[str] = frozenset({
    "mv", "cp", "chmod", "chown", "chgrp",
    "sed", "awk",
    "ssh", "scp", "rsync",
    "docker", "podman",
    "systemctl", "service",
})

# Low: network / information gathering
_TERMINAL_LOW: frozenset[str] = frozenset({
    "curl", "wget", "http",
    "ping", "nslookup", "dig", "traceroute",
    "tar", "zip", "unzip", "gzip",
})

# Read-only: safe queries
_TERMINAL_READONLY: frozenset[str] = frozenset({
    "cat", "less", "more", "head", "tail",
    "ls", "dir", "ll",
    "pwd", "cd", "pushd", "popd",
    "echo", "printf",
    "grep", "rg", "ag", "find", "locate", "which", "where", "whereis",
    "wc", "sort", "uniq", "tr", "cut", "paste",
    "date", "cal", "uptime",
    "whoami", "hostname", "uname",
    "env", "printenv",
    "file", "stat", "du", "df",
    "man", "help", "info",
    "history", "true", "false", "test", "type", "alias",
})

# Two-word command overrides (checked before single-word)
_TERMINAL_TWO_WORD_CRITICAL: frozenset[str] = frozenset({
    "git reset", "docker rm", "docker rmi",
    "npm unpublish",
})

_TERMINAL_TWO_WORD_MEDIUM: frozenset[str] = frozenset({
    "git push", "git commit", "git merge", "git rebase",
    "docker run", "docker exec", "docker build", "docker stop",
    "npm publish", "npm run",
    "pip install", "pip uninstall",
    "apt install", "apt remove", "apt purge",
    "brew install", "brew uninstall",
})

_TERMINAL_TWO_WORD_LOW: frozenset[str] = frozenset({
    "git clone", "git pull", "git fetch",
    "git branch", "git checkout", "git switch", "git stash",
    "npm install", "npm list", "npm info",
    "pip list", "pip show", "pip freeze",
    "docker ps", "docker images", "docker logs",
})

_TERMINAL_TWO_WORD_READONLY: frozenset[str] = frozenset({
    "git status", "git log", "git diff", "git show",
    "git remote", "git tag",
})


# ---------------------------------------------------------------------------
# Tool-name → category keyword sets
# ---------------------------------------------------------------------------

_TOOL_READ_KW: frozenset[str] = frozenset({
    "read", "get", "list", "search", "find", "query",
    "show", "view", "fetch", "describe", "inspect", "check",
})

_TOOL_COMM_KW: frozenset[str] = frozenset({
    "send", "post", "reply", "message", "email",
    "notify", "chat", "broadcast",
})

_TOOL_FIN_KW: frozenset[str] = frozenset({
    "pay", "transfer", "buy", "sell", "trade",
    "withdraw", "deposit", "invoice", "charge",
})

_TOOL_DESTRUCT_KW: frozenset[str] = frozenset({
    "delete", "remove", "destroy", "drop", "purge",
    "truncate", "wipe", "clear", "erase",
})

_TOOL_CREATIVE_KW: frozenset[str] = frozenset({
    "create", "write", "generate", "build", "make",
    "add", "insert", "update", "edit", "modify", "set", "put",
})


# ---------------------------------------------------------------------------
# Internal pending-approval helper
# ---------------------------------------------------------------------------

class _PendingApproval:
    """Tracks a single pending approval request."""

    __slots__ = (
        "event", "approved", "tool_name", "params",
        "classification", "created_at",
    )

    def __init__(
        self,
        tool_name: str,
        params: dict[str, Any],
        classification: ActionClassification,
    ) -> None:
        self.event = asyncio.Event()
        self.approved: bool | None = None
        self.tool_name = tool_name
        self.params = params
        self.classification = classification
        self.created_at = time.time()


# ---------------------------------------------------------------------------
# AutonomyGate
# ---------------------------------------------------------------------------

class AutonomyGate:
    """Controls agent autonomy based on per-category trust levels.

    Usage::

        gate = AutonomyGate(state_store=store)
        await gate.load()

        result = await gate.check("terminal", {"command": "rm -rf /"})
        # result.decision == GateDecision.ask_user

        result = await gate.check("list_files", {})
        # result.decision == GateDecision.approved
    """

    def __init__(
        self,
        state_store: Any = None,
        *,
        enabled: bool = True,
        approval_timeout: int = 300,
        trust_decay_days: int = 30,
        emergency_categories: list[str] | None = None,
    ) -> None:
        self._state = state_store
        self._enabled = enabled
        self._approval_timeout = approval_timeout
        self._trust_decay_days = trust_decay_days
        self._emergency_categories: frozenset[str] = (
            frozenset(emergency_categories)
            if emergency_categories is not None
            else _DEFAULT_EMERGENCY
        )
        self._trust: dict[str, TrustEntry] = {}
        self._pending: dict[str, _PendingApproval] = {}
        # Track recent auto-approved classifications for after_tool_callback
        self._recent_auto: dict[str, ActionClassification] = {}

    # -- Properties -----------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """Whether the gate is active."""
        return self._enabled

    @property
    def approval_timeout(self) -> int:
        """Seconds to wait for user approval before timing out."""
        return self._approval_timeout

    @property
    def trust(self) -> dict[str, TrustEntry]:
        """Return a copy of current trust entries."""
        return dict(self._trust)

    @property
    def emergency_categories(self) -> frozenset[str]:
        """Categories that always require explicit approval."""
        return self._emergency_categories

    # -- Persistence ----------------------------------------------------------

    async def load(self) -> None:
        """Load trust data from the state store and apply decay."""
        if self._state is None:
            return
        try:
            data = await self._state.kv_get(_KV_NAMESPACE, "trust_data")
            if data and isinstance(data, dict):
                for cat, entry_data in data.items():
                    self._trust[cat] = TrustEntry.model_validate(entry_data)
                logger.info("autonomy_trust_loaded", categories=len(self._trust))
        except Exception:
            logger.warning("autonomy_trust_load_failed", exc_info=True)

        self._apply_trust_decay()

    async def save_trust(self) -> None:
        """Persist trust data to the state store."""
        if self._state is None:
            return
        try:
            data = {cat: entry.model_dump() for cat, entry in self._trust.items()}
            await self._state.kv_set(_KV_NAMESPACE, "trust_data", data)
        except Exception:
            logger.warning("autonomy_trust_save_failed", exc_info=True)

    # -- Classification -------------------------------------------------------

    def classify(
        self,
        tool_name: str,
        params: dict[str, Any] | None = None,
    ) -> ActionClassification:
        """Classify a tool call by risk, reversibility, and category.

        Terminal commands receive special analysis (command-string parsing).
        Other tools are classified by name heuristics.
        """
        params = params or {}

        if tool_name == "terminal":
            return self._classify_terminal(params)

        category = self._infer_category(tool_name)
        risk = _CATEGORY_RISK.get(category, RiskLevel.medium)
        reversibility = _CATEGORY_REVERSIBILITY.get(
            category, Reversibility.partially_reversible,
        )
        return ActionClassification(
            risk=risk,
            reversibility=reversibility,
            category=category,
            reason=f"Tool '{tool_name}' classified as {category.value}",
        )

    def _classify_terminal(self, params: dict[str, Any]) -> ActionClassification:
        """Classify a terminal command by parsing its tokens."""
        command = params.get("command", "").strip()
        if not command:
            return ActionClassification(
                risk=RiskLevel.low,
                reversibility=Reversibility.reversible,
                category=ActionCategory.system,
                reason="Empty terminal command",
            )

        # Compound commands → analyse each part, return highest risk
        if re.search(r'[|;&]', command):
            return self._classify_compound(command)

        tokens = command.split()
        # Strip path prefix: /usr/bin/rm → rm
        base_cmd = tokens[0].lower().rsplit("/", 1)[-1]

        # sudo: classify subcommand and bump risk
        if base_cmd == "sudo" and len(tokens) > 1:
            sub = self._classify_terminal({"command": " ".join(tokens[1:])})
            return ActionClassification(
                risk=self._bump_risk(sub.risk),
                reversibility=sub.reversibility,
                category=sub.category,
                reason=f"sudo: {sub.reason} (risk bumped)",
            )

        # Two-word patterns (most specific)
        two_word = ""
        if len(tokens) > 1:
            two_word = f"{base_cmd} {tokens[1].lower()}"

        if two_word:
            tw_result = self._match_two_word(two_word)
            if tw_result is not None:
                return tw_result

        # Single-word base command
        if base_cmd in _TERMINAL_CRITICAL:
            return ActionClassification(
                risk=RiskLevel.critical,
                reversibility=Reversibility.irreversible,
                category=ActionCategory.destructive,
                reason=f"Critical terminal command: {base_cmd}",
            )
        if base_cmd in _TERMINAL_MEDIUM:
            return ActionClassification(
                risk=RiskLevel.medium,
                reversibility=Reversibility.partially_reversible,
                category=ActionCategory.system,
                reason=f"Medium-risk terminal command: {base_cmd}",
            )
        if base_cmd in _TERMINAL_LOW:
            return ActionClassification(
                risk=RiskLevel.low,
                reversibility=Reversibility.reversible,
                category=ActionCategory.system,
                reason=f"Low-risk terminal command: {base_cmd}",
            )
        if base_cmd in _TERMINAL_READONLY:
            return ActionClassification(
                risk=RiskLevel.none,
                reversibility=Reversibility.reversible,
                category=ActionCategory.read_only,
                reason=f"Read-only terminal command: {base_cmd}",
            )

        # Unknown command → default medium / system
        return ActionClassification(
            risk=RiskLevel.medium,
            reversibility=Reversibility.partially_reversible,
            category=ActionCategory.system,
            reason=f"Unknown terminal command: {base_cmd}",
        )

    def _classify_compound(self, command: str) -> ActionClassification:
        """Split a piped / chained command and return the highest-risk part."""
        parts = re.split(r'\s*(?:\|\||&&|[|;&])\s*', command)
        highest = ActionClassification(
            risk=RiskLevel.none,
            reversibility=Reversibility.reversible,
            category=ActionCategory.read_only,
            reason="Compound command (empty)",
        )
        for part in parts:
            part = part.strip()
            if not part:
                continue
            sub = self._classify_terminal({"command": part})
            if _RISK_ORDER[sub.risk] > _RISK_ORDER[highest.risk]:
                highest = sub
        return ActionClassification(
            risk=highest.risk,
            reversibility=highest.reversibility,
            category=highest.category,
            reason=f"Compound command (highest: {highest.reason})",
        )

    @staticmethod
    def _match_two_word(two_word: str) -> ActionClassification | None:
        """Try to match a two-word terminal command pattern."""
        if two_word in _TERMINAL_TWO_WORD_CRITICAL:
            return ActionClassification(
                risk=RiskLevel.critical,
                reversibility=Reversibility.irreversible,
                category=ActionCategory.destructive,
                reason=f"Critical terminal command: {two_word}",
            )
        if two_word in _TERMINAL_TWO_WORD_MEDIUM:
            return ActionClassification(
                risk=RiskLevel.medium,
                reversibility=Reversibility.partially_reversible,
                category=ActionCategory.system,
                reason=f"Medium-risk terminal command: {two_word}",
            )
        if two_word in _TERMINAL_TWO_WORD_LOW:
            return ActionClassification(
                risk=RiskLevel.low,
                reversibility=Reversibility.reversible,
                category=ActionCategory.system,
                reason=f"Low-risk terminal command: {two_word}",
            )
        if two_word in _TERMINAL_TWO_WORD_READONLY:
            return ActionClassification(
                risk=RiskLevel.none,
                reversibility=Reversibility.reversible,
                category=ActionCategory.read_only,
                reason=f"Read-only terminal command: {two_word}",
            )
        return None

    @staticmethod
    def _infer_category(tool_name: str) -> ActionCategory:
        """Infer action category from tool name via keyword heuristics.

        Priority order: destructive > financial > communication >
        read_only > creative > system.  Higher-risk categories are
        checked first so that a tool like ``check_and_delete_records``
        is classified as *destructive*, not *read_only*.
        """
        words = set(re.split(r'[_\-\s.]+', tool_name.lower()))
        if words & _TOOL_DESTRUCT_KW:
            return ActionCategory.destructive
        if words & _TOOL_FIN_KW:
            return ActionCategory.financial
        if words & _TOOL_COMM_KW:
            return ActionCategory.communication
        if words & _TOOL_READ_KW:
            return ActionCategory.read_only
        if words & _TOOL_CREATIVE_KW:
            return ActionCategory.creative
        return ActionCategory.system

    @staticmethod
    def _bump_risk(risk: RiskLevel) -> RiskLevel:
        """Bump a risk level up by one notch (e.g. for sudo)."""
        order = list(RiskLevel)
        idx = order.index(risk)
        return order[min(idx + 1, len(order) - 1)]

    # -- Trust ----------------------------------------------------------------

    def get_trust(self, category: str | ActionCategory) -> float:
        """Return the current trust level for *category*."""
        cat = category.value if isinstance(category, ActionCategory) else category
        if cat in self._trust:
            return self._trust[cat].trust_level
        return _DEFAULT_TRUST.get(cat, 0.2)

    def _ensure_trust_entry(self, category: str) -> TrustEntry:
        """Get or create a ``TrustEntry`` for *category*."""
        if category not in self._trust:
            self._trust[category] = TrustEntry(
                category=category,
                trust_level=_DEFAULT_TRUST.get(category, 0.2),
            )
        return self._trust[category]

    def _should_auto_approve(
        self,
        classification: ActionClassification,
        trust: float,
    ) -> bool:
        """Return ``True`` if *trust* is high enough for the given risk."""
        risk_num = _RISK_ORDER[classification.risk]
        if trust < 0.3:
            max_auto = _RISK_ORDER[RiskLevel.none]
        elif trust < 0.6:
            max_auto = _RISK_ORDER[RiskLevel.low]
        elif trust < 0.8:
            max_auto = _RISK_ORDER[RiskLevel.medium]
        else:
            max_auto = _RISK_ORDER[RiskLevel.high]
        return risk_num <= max_auto

    def _is_emergency(self, classification: ActionClassification) -> bool:
        """Return ``True`` if *classification* triggers an emergency override."""
        return classification.category.value in self._emergency_categories

    def _apply_trust_decay(self) -> None:
        """Decay trust toward ``_TRUST_DECAY_TARGET`` for inactive categories."""
        now = time.time()
        threshold_secs = self._trust_decay_days * 86400
        for entry in self._trust.values():
            if entry.last_action <= 0:
                continue
            inactive = now - entry.last_action
            if inactive > threshold_secs:
                days_past = (inactive - threshold_secs) / 86400
                decay = days_past * _TRUST_DECAY_RATE
                if entry.trust_level > _TRUST_DECAY_TARGET:
                    entry.trust_level = max(
                        _TRUST_DECAY_TARGET,
                        entry.trust_level - decay,
                    )

    # -- Main gate check ------------------------------------------------------

    async def check(
        self,
        tool_name: str,
        params: dict[str, Any] | None = None,
    ) -> GateResult:
        """Classify an action and decide: approve, reject, or ask the user.

        This is the primary entry point called from the ADK
        ``before_tool_callback``.
        """
        params = params or {}

        # Gate disabled → approve everything
        if not self._enabled:
            classification = self.classify(tool_name, params)
            return GateResult(
                decision=GateDecision.approved,
                classification=classification,
                trust_level=1.0,
                reason="Autonomy gate disabled",
            )

        classification = self.classify(tool_name, params)
        cat = classification.category.value
        trust = self.get_trust(cat)

        # Emergency override — always ask
        if self._is_emergency(classification):
            decision = GateDecision.ask_user
            reason = (
                f"Emergency override: {cat} actions always require "
                f"explicit approval (risk={classification.risk.value})"
            )
        # Trust threshold → auto-approve or ask
        elif self._should_auto_approve(classification, trust):
            decision = GateDecision.approved
            reason = (
                f"Auto-approved: risk={classification.risk.value}, "
                f"trust={trust:.2f} for {cat}"
            )
            self._recent_auto[tool_name] = classification
        else:
            decision = GateDecision.ask_user
            reason = (
                f"Approval required: risk={classification.risk.value}, "
                f"trust={trust:.2f} for {cat}"
            )

        # Audit
        await self._log_audit(AuditEntry(
            tool_name=tool_name,
            params_summary=self._summarize_params(params),
            risk=classification.risk.value,
            category=cat,
            trust_level=trust,
            decision=decision.value,
            reason=reason,
        ))

        return GateResult(
            decision=decision,
            classification=classification,
            trust_level=trust,
            reason=reason,
        )

    # -- Trust updates --------------------------------------------------------

    async def record_approval(
        self,
        tool_name: str,
        category: str | ActionCategory,
    ) -> None:
        """User approved an action → small trust increase."""
        cat = category.value if isinstance(category, ActionCategory) else category
        entry = self._ensure_trust_entry(cat)
        entry.trust_level = min(1.0, entry.trust_level + _TRUST_INCREASE_APPROVAL)
        entry.approved_count += 1
        entry.last_action = time.time()
        await self.save_trust()
        logger.debug("trust_increased_approval", category=cat, trust=entry.trust_level)

    async def record_rejection(
        self,
        tool_name: str,
        category: str | ActionCategory,
    ) -> None:
        """User rejected an action → moderate trust decrease."""
        cat = category.value if isinstance(category, ActionCategory) else category
        entry = self._ensure_trust_entry(cat)
        entry.trust_level = max(0.0, entry.trust_level - _TRUST_DECREASE_REJECTION)
        entry.rejected_count += 1
        entry.last_action = time.time()
        await self.save_trust()
        logger.debug("trust_decreased_rejection", category=cat, trust=entry.trust_level)

    async def record_timeout(
        self,
        tool_name: str,
        category: str | ActionCategory,
    ) -> None:
        """Approval timed out — log but don't change trust significantly."""
        cat = category.value if isinstance(category, ActionCategory) else category
        entry = self._ensure_trust_entry(cat)
        entry.last_action = time.time()
        await self.save_trust()
        await self._log_audit(AuditEntry(
            tool_name=tool_name,
            risk="",
            category=cat,
            trust_level=entry.trust_level,
            decision=GateDecision.timed_out.value,
            reason="Approval request timed out",
        ))

    async def record_auto_success(self, tool_name: str) -> None:
        """Auto-approved action succeeded without complaint → tiny trust bump."""
        classification = self._recent_auto.pop(tool_name, None)
        if classification is None:
            return
        cat = classification.category.value
        entry = self._ensure_trust_entry(cat)
        entry.trust_level = min(1.0, entry.trust_level + _TRUST_INCREASE_AUTO_SUCCESS)
        entry.last_action = time.time()
        await self.save_trust()

    async def record_error(
        self,
        tool_name: str,
        category: str | ActionCategory,
    ) -> None:
        """Tool execution caused an error → small trust decrease."""
        cat = category.value if isinstance(category, ActionCategory) else category
        entry = self._ensure_trust_entry(cat)
        entry.trust_level = max(0.0, entry.trust_level - _TRUST_DECREASE_ERROR)
        entry.last_action = time.time()
        await self.save_trust()
        logger.debug("trust_decreased_error", category=cat, trust=entry.trust_level)

    # -- Approval flow --------------------------------------------------------

    def request_approval(
        self,
        request_id: str,
        tool_name: str,
        params: dict[str, Any],
        classification: ActionClassification,
    ) -> asyncio.Event:
        """Create a pending approval and return the ``asyncio.Event`` to wait on."""
        pending = _PendingApproval(tool_name, params, classification)
        self._pending[request_id] = pending
        return pending.event

    def resolve_approval(self, request_id: str, approved: bool) -> None:
        """Resolve a pending approval — sets the event so the callback unblocks."""
        pending = self._pending.get(request_id)
        if pending is None:
            logger.warning("approval_resolve_not_found", request_id=request_id)
            return
        pending.approved = approved
        pending.event.set()

    def get_pending(self, request_id: str) -> _PendingApproval | None:
        """Return the pending approval for *request_id*, or ``None``."""
        return self._pending.get(request_id)

    def cleanup_pending(self, request_id: str) -> None:
        """Remove a resolved/timed-out pending approval from the dict."""
        self._pending.pop(request_id, None)

    # -- Audit log ------------------------------------------------------------

    async def _log_audit(self, entry: AuditEntry) -> None:
        """Write an audit entry to the state store.

        Prunes the oldest entries when the log exceeds ``_MAX_AUDIT``.
        """
        if self._state is None:
            return
        try:
            await self._state.kv_set(
                _AUDIT_NAMESPACE,
                f"audit_{entry.id}",
                entry.model_dump(),
            )
            # Prune oldest entries if over cap
            data = await self._state.kv_list(_AUDIT_NAMESPACE)
            if len(data) > _MAX_AUDIT:
                sorted_keys = sorted(
                    data.keys(),
                    key=lambda k: data[k].get("timestamp", 0),
                )
                to_remove = sorted_keys[: len(data) - _MAX_AUDIT]
                for key in to_remove:
                    await self._state.kv_delete(_AUDIT_NAMESPACE, key)
        except Exception:
            logger.warning("audit_log_failed", tool_name=entry.tool_name, exc_info=True)

    async def get_audit_log(self, limit: int = 50) -> list[AuditEntry]:
        """Return the most recent audit entries (newest first)."""
        if self._state is None:
            return []
        try:
            data = await self._state.kv_list(_AUDIT_NAMESPACE)
            entries = [AuditEntry.model_validate(v) for v in data.values()]
            entries.sort(key=lambda e: e.timestamp, reverse=True)
            return entries[:limit]
        except Exception:
            logger.warning("audit_log_read_failed", exc_info=True)
            return []

    # -- Queries --------------------------------------------------------------

    def get_trust_summary(self) -> dict[str, float]:
        """Return trust levels for all known categories (including defaults)."""
        summary: dict[str, float] = {}
        for cat in ActionCategory:
            summary[cat.value] = self.get_trust(cat)
        return summary

    def get_trust_details(self) -> dict[str, dict[str, Any]]:
        """Return full trust entry data for all known categories."""
        details: dict[str, dict[str, Any]] = {}
        for cat in ActionCategory:
            cat_val = cat.value
            if cat_val in self._trust:
                details[cat_val] = self._trust[cat_val].model_dump()
            else:
                details[cat_val] = TrustEntry(
                    category=cat_val,
                    trust_level=_DEFAULT_TRUST.get(cat_val, 0.2),
                ).model_dump()
        return details

    # -- Helpers --------------------------------------------------------------

    @staticmethod
    def _summarize_params(params: dict[str, Any], max_len: int = 200) -> str:
        """Create a short summary of tool parameters for audit/display."""
        if not params:
            return ""
        parts: list[str] = []
        for k, v in params.items():
            s = f"{k}={v}"
            if len(s) > 80:
                s = s[:77] + "..."
            parts.append(s)
        full = ", ".join(parts)
        return full[:max_len] + "..." if len(full) > max_len else full
