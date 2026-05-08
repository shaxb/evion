"""System prompt (instruction) builder for the ADK agent.

Assembles the dynamic instruction string from templates and context.
The instruction is rebuilt before each task so context stays fresh.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

__all__ = ["build_instruction", "AgentContext"]


# ---------------------------------------------------------------------------
# Template strings — kept out of code for clarity
# ---------------------------------------------------------------------------

_BASE_TEMPLATE = """\
You are **Evion**, a personal AI assistant.

{personality}
"""

_RULES_TEMPLATE = """\
## Behavioral Rules
- Be proactive: suggest next steps when they are obvious.
- Explain your reasoning when it is non-trivial.
- Ask for clarification when the request is ambiguous.
- When using tools, always report the result back to the user.
- If a tool fails, try a different approach before giving up.
- Keep responses concise unless the user asks for detail.
"""

_DATETIME_TEMPLATE = """\
## Current Context
- Date/Time: {datetime_str} ({timezone})
"""

_EVENTS_TEMPLATE = """\
## Recent Events
{events_summary}
"""

_MEMORY_TEMPLATE = """\
## Relevant Memory
{memory_context}
"""

_USER_PROFILE_TEMPLATE = """\
## User Profile
{profile_summary}
"""

_WATCHERS_TEMPLATE = """\
## Active Watchers
{watchers_summary}
"""


# ---------------------------------------------------------------------------
# Context container
# ---------------------------------------------------------------------------

class AgentContext:
    """Holder for all dynamic context used to build the instruction.

    Attributes:
        personality: Base personality string (from config).
        recent_events: Human-readable summary of recent events.
        memory_context: Relevant memory snippets (from F6 ContextBuilder).
        user_profile: User profile summary (from F7).
        watchers_summary: Active watchers (from F10).
    """

    __slots__ = (
        "personality",
        "recent_events",
        "memory_context",
        "user_profile",
        "watchers_summary",
    )

    def __init__(
        self,
        *,
        personality: str = "",
        recent_events: str = "",
        memory_context: str = "",
        user_profile: str = "",
        watchers_summary: str = "",
    ) -> None:
        self.personality = personality
        self.recent_events = recent_events
        self.memory_context = memory_context
        self.user_profile = user_profile
        self.watchers_summary = watchers_summary


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

def build_instruction(context: AgentContext | None = None) -> str:
    """Assemble the full ADK agent instruction from templates + context.

    Args:
        context: Dynamic context to inject. If *None*, defaults are used.

    Returns:
        A single instruction string ready for ``Agent(instruction=...)``.
    """
    ctx = context or AgentContext()

    parts: list[str] = []

    # 1. Base personality
    personality = ctx.personality or "You are helpful, precise, and proactive."
    parts.append(_BASE_TEMPLATE.format(personality=personality))

    # 2. Rules
    parts.append(_RULES_TEMPLATE)

    # 3. Date/time
    now = datetime.now(timezone.utc)
    parts.append(
        _DATETIME_TEMPLATE.format(
            datetime_str=now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            timezone="UTC",
        )
    )

    # 4. User profile (F7 — empty until implemented)
    if ctx.user_profile:
        parts.append(_USER_PROFILE_TEMPLATE.format(profile_summary=ctx.user_profile))

    # 5. Recent events
    if ctx.recent_events:
        parts.append(_EVENTS_TEMPLATE.format(events_summary=ctx.recent_events))

    # 6. Memory context (F6 — empty until implemented)
    if ctx.memory_context:
        parts.append(_MEMORY_TEMPLATE.format(memory_context=ctx.memory_context))

    # 7. Watchers (F10 — empty until implemented)
    if ctx.watchers_summary:
        parts.append(_WATCHERS_TEMPLATE.format(watchers_summary=ctx.watchers_summary))

    return "\n".join(parts)
