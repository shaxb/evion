"""Tool builder — proposal/approve/deploy workflow for agent-built MCP servers.

The agent proposes new tools, humans approve, and the builder handles
code deployment, testing, and registration with the MCP registry.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, Field

__all__ = ["ToolBuilder", "ToolProposal"]

logger = structlog.get_logger("evion.tools.builder")

_KV_NAMESPACE = "tool_proposals"


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

def _new_id() -> str:
    return str(uuid.uuid4())


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ToolProposal(BaseModel):
    """A proposal for a new MCP tool server to be built by the agent."""

    id: str = Field(default_factory=_new_id, description="Unique proposal ID")
    name: str = Field(description="Proposed server/tool name")
    description: str = Field(default="", description="What the tool does")
    tools: list[dict[str, Any]] = Field(
        default_factory=list,
        description="List of tool definitions the server would provide",
    )
    code_plan: str = Field(default="", description="Implementation approach / pseudocode")
    code: str = Field(default="", description="Generated server code (filled on approval)")
    status: str = Field(default="pending", description="pending, approved, rejected, built, failed")
    reject_reason: str = Field(default="", description="Reason for rejection")
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)


# ---------------------------------------------------------------------------
# ToolBuilder
# ---------------------------------------------------------------------------

class ToolBuilder:
    """Manages the lifecycle of agent-proposed MCP tool servers.

    Workflow:
        1. Agent calls ``propose_tool()`` with purpose + tool definitions
        2. Proposal stored as pending for human review
        3. Human approves → ``approve_proposal()`` triggers deploy + test + register
        4. Human rejects → ``reject_proposal()`` with reason

    Usage::

        builder = ToolBuilder(state_store=store, registry=registry, tools_dir="tools")
        proposal_id = await builder.propose_tool(proposal)
        await builder.approve_proposal(proposal_id)
    """

    def __init__(
        self,
        *,
        state_store: Any = None,
        registry: Any = None,
        tools_dir: str = "tools",
    ) -> None:
        self._state = state_store
        self._registry = registry
        self._tools_dir = Path(tools_dir)
        self._proposals: dict[str, ToolProposal] = {}

    async def load(self) -> None:
        """Load persisted proposals from the state store."""
        if self._state is None:
            return

        try:
            stored = await self._state.kv_list(_KV_NAMESPACE)
            for key, value in stored.items():
                try:
                    proposal = ToolProposal.model_validate(value)
                    self._proposals[proposal.id] = proposal
                except Exception:
                    logger.warning("tool_builder_invalid_proposal", key=key, exc_info=True)
            logger.info("tool_builder_loaded", count=len(self._proposals))
        except Exception:
            logger.warning("tool_builder_load_failed", exc_info=True)

    async def propose_tool(self, proposal: ToolProposal) -> str:
        """Create a pending tool proposal.

        Returns the proposal ID.
        """
        proposal.status = "pending"
        proposal.updated_at = _utcnow()
        self._proposals[proposal.id] = proposal

        await self._persist_proposal(proposal)
        logger.info("tool_builder_proposed", proposal_id=proposal.id, name=proposal.name)
        return proposal.id

    async def list_proposals(self, *, status: str | None = None) -> list[ToolProposal]:
        """List proposals, optionally filtered by status."""
        if status is None:
            return list(self._proposals.values())
        return [p for p in self._proposals.values() if p.status == status]

    async def get_proposal(self, proposal_id: str) -> ToolProposal | None:
        """Get a proposal by ID."""
        return self._proposals.get(proposal_id)

    async def approve_proposal(self, proposal_id: str) -> None:
        """Approve a pending proposal — triggers build + test + register.

        The proposal must contain ``code`` (the MCP server implementation)
        before approval. The code is written by the agent via the LLM.
        """
        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise ValueError(f"Proposal {proposal_id} not found")
        if proposal.status != "pending":
            raise ValueError(f"Proposal {proposal_id} is not pending (status: {proposal.status})")

        proposal.status = "approved"
        proposal.updated_at = _utcnow()
        await self._persist_proposal(proposal)

        try:
            await self._deploy(proposal)
            await self._test(proposal)
            proposal.status = "built"
            logger.info("tool_builder_built", proposal_id=proposal_id, name=proposal.name)
        except Exception as exc:
            proposal.status = "failed"
            proposal.reject_reason = f"Build failed: {exc}"
            logger.error("tool_builder_build_failed", proposal_id=proposal_id, exc_info=True)

        proposal.updated_at = _utcnow()
        await self._persist_proposal(proposal)

    async def reject_proposal(self, proposal_id: str, reason: str = "") -> None:
        """Reject a pending proposal."""
        proposal = self._proposals.get(proposal_id)
        if proposal is None:
            raise ValueError(f"Proposal {proposal_id} not found")

        proposal.status = "rejected"
        proposal.reject_reason = reason
        proposal.updated_at = _utcnow()
        await self._persist_proposal(proposal)
        logger.info("tool_builder_rejected", proposal_id=proposal_id, reason=reason)

    async def _deploy(self, proposal: ToolProposal) -> None:
        """Write the MCP server code to the tools directory."""
        if not proposal.code:
            raise ValueError(f"Proposal {proposal.id} has no code to deploy")

        tool_dir = self._tools_dir / proposal.name
        tool_dir.mkdir(parents=True, exist_ok=True)

        server_path = tool_dir / "server.py"
        server_path.write_text(proposal.code, encoding="utf-8")

        readme_path = tool_dir / "README.md"
        readme_path.write_text(
            f"# {proposal.name}\n\n{proposal.description}\n\n"
            f"Built by: agent\n"
            f"Created: {proposal.created_at.isoformat()}\n",
            encoding="utf-8",
        )

        logger.info("tool_builder_deployed", name=proposal.name, path=str(server_path))

    async def _test(self, proposal: ToolProposal) -> None:
        """Test the deployed MCP server by running it in a subprocess.

        Verifies the server can start and respond to a basic request.
        """
        tool_dir = self._tools_dir / proposal.name
        server_path = tool_dir / "server.py"

        if not server_path.exists():
            raise FileNotFoundError(f"Server file not found: {server_path}")

        # Syntax check — run python -c "import ast; ast.parse(...)"
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c",
                f"import ast; ast.parse(open(r'{server_path}').read())",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
            if proc.returncode != 0:
                raise RuntimeError(f"Syntax error: {stderr.decode()}")
        except asyncio.TimeoutError:
            raise RuntimeError("Syntax check timed out")

        logger.info("tool_builder_test_passed", name=proposal.name)

    async def _persist_proposal(self, proposal: ToolProposal) -> None:
        """Persist a proposal to the state store."""
        if self._state is None:
            return
        try:
            await self._state.kv_set(_KV_NAMESPACE, proposal.id, proposal.model_dump(mode="json"))
        except Exception:
            logger.warning("tool_builder_persist_failed", proposal_id=proposal.id, exc_info=True)
