"""Interactive CLI REPL for Evion.

Provides the primary conversational interface using ``prompt_toolkit``.
The CLI:
- Reads natural language input and publishes ``Command`` events.
- Displays ``OutgoingMessage`` responses from the agent.
- Shows ``Notification`` events inline (above the input line).
- Handles ``ApprovalRequest`` events with y/n prompts.
- Supports slash-commands (``/status``, ``/tools``, ``/quit``, etc.).
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.output import create_output
from prompt_toolkit.patch_stdout import patch_stdout

from evion.core.bus import EventBus
from evion.core.events import (
    ApprovalRequest,
    ApprovalResponse,
    Command,
    Event,
    Notification,
    OutgoingMessage,
    Priority,
    SystemEvent,
)

__all__ = ["CLIInterface"]

logger = structlog.get_logger("evion.interface.cli")


# ---------------------------------------------------------------------------
# Urgency → ANSI colour codes
# ---------------------------------------------------------------------------

_URGENCY_STYLES: dict[str, str] = {
    "critical": "\033[1;31m",  # bold red
    "high": "\033[33m",        # yellow
    "normal": "\033[0m",       # default
    "low": "\033[2m",          # dim
}
_RESET = "\033[0m"

_RISK_STYLES: dict[str, str] = {
    "critical": "\033[1;31m",
    "high": "\033[33m",
    "medium": "\033[36m",
    "low": "\033[32m",
    "none": "\033[2m",
}


# ---------------------------------------------------------------------------
# prompt_toolkit session factory
# ---------------------------------------------------------------------------

def _create_prompt_session(prompt_string: str) -> PromptSession[str]:
    """Create a ``PromptSession`` that works in both real consoles and tests.

    On Windows Git Bash / Cygwin / pytest the default Win32 output backend
    fails.  We fall back to the Vt100 output on ``sys.stdout`` so that the
    session can still be created.
    """
    try:
        return PromptSession(message=prompt_string)
    except Exception:
        # Fall back to Vt100 output (works in Git Bash, pytest, CI)
        import os
        import sys

        from prompt_toolkit.output.vt100 import Vt100_Output

        def _get_size() -> tuple[int, int]:
            try:
                cols, rows = os.get_terminal_size()
                from prompt_toolkit.data_structures import Size
                return Size(rows=rows, columns=cols)
            except (ValueError, OSError):
                from prompt_toolkit.data_structures import Size
                return Size(rows=24, columns=80)

        output = Vt100_Output(sys.stdout, get_size=_get_size)
        return PromptSession(message=prompt_string, output=output)


# ---------------------------------------------------------------------------
# CLIInterface
# ---------------------------------------------------------------------------

class CLIInterface:
    """Interactive REPL that bridges user ↔ event bus.

    Usage (typically called by ``Runtime``)::

        cli = CLIInterface(bus=bus, runtime=runtime)
        await cli.start()   # subscribe to bus events
        await cli.run()     # REPL loop — blocks until /quit
        await cli.stop()    # unsubscribe
    """

    def __init__(
        self,
        *,
        bus: EventBus,
        runtime: Any = None,
        prompt_string: str = "evion> ",
    ) -> None:
        self._bus = bus
        self._runtime = runtime
        self._prompt = prompt_string
        self._running = False
        self._sub_ids: list[str] = []
        self._start_time: float = 0.0

        # Pending approval requests awaiting user response
        self._pending_approvals: dict[str, ApprovalRequest] = {}
        self._approval_queue: asyncio.Queue[ApprovalRequest] = asyncio.Queue()

        # Response collection for the current query
        self._response_event: asyncio.Event = asyncio.Event()
        self._response_buffer: list[str] = []

        # prompt_toolkit session (created in start() within the event loop)
        self._session: PromptSession[str] | None = None

    # -- Properties -----------------------------------------------------------

    @property
    def running(self) -> bool:
        """Whether the REPL is currently active."""
        return self._running

    @property
    def prompt_string(self) -> str:
        """The current prompt string."""
        return self._prompt

    # -- Lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        """Subscribe to bus events and prepare the prompt session."""
        self._start_time = time.monotonic()

        # Subscribe to relevant event types
        self._sub_ids.append(
            self._bus.subscribe(
                self._on_outgoing_message,
                event_types=["outgoing_message"],
            )
        )
        self._sub_ids.append(
            self._bus.subscribe(
                self._on_notification,
                event_types=["notification"],
            )
        )
        self._sub_ids.append(
            self._bus.subscribe(
                self._on_approval_request,
                event_types=["approval_request"],
            )
        )
        self._sub_ids.append(
            self._bus.subscribe(
                self._on_system_event,
                event_types=["system_event"],
            )
        )

        self._session = _create_prompt_session(self._prompt)
        self._running = True
        logger.info("cli_started")

    async def stop(self) -> None:
        """Unsubscribe from bus events and mark as stopped."""
        self._running = False
        for sid in self._sub_ids:
            self._bus.unsubscribe(sid)
        self._sub_ids.clear()
        logger.info("cli_stopped")

    # -- REPL loop ------------------------------------------------------------

    async def run(self) -> None:
        """Main REPL loop — read input, dispatch, display responses.

        Runs until the user types ``/quit`` or ``/exit``, or
        ``self._running`` is set to ``False`` externally.
        """
        self._print_banner()

        with patch_stdout():
            while self._running:
                # 1. Handle pending approval requests first
                await self._process_pending_approvals()

                # 2. Read user input
                try:
                    user_input = await self._read_input()
                except (EOFError, KeyboardInterrupt):
                    # Ctrl-D or Ctrl-C — treat as quit
                    await self._handle_quit()
                    break

                if user_input is None:
                    continue

                text = user_input.strip()
                if not text:
                    continue

                # 3. Slash commands
                if text.startswith("/"):
                    should_quit = await self._handle_slash_command(text)
                    if should_quit:
                        break
                    continue

                # 4. Natural language — publish as Command and wait for response
                await self._send_and_wait(text)

    async def _read_input(self) -> str | None:
        """Read a line from the user using prompt_toolkit."""
        if self._session is None:
            return None
        try:
            return await self._session.prompt_async()
        except (EOFError, KeyboardInterrupt):
            raise

    async def _send_and_wait(self, text: str) -> None:
        """Publish a Command event and wait for the agent's response."""
        # Reset response collection
        self._response_buffer.clear()
        self._response_event.clear()

        # Publish user input as a Command event
        await self._bus.publish(Command(
            source="cli",
            raw_input=text,
            metadata={"channel": "cli", "user_id": "default"},
        ))

        # Wait for response (with timeout)
        try:
            await asyncio.wait_for(self._response_event.wait(), timeout=300)
        except asyncio.TimeoutError:
            self._print_system("Response timed out.")

    # -- Event handlers -------------------------------------------------------

    async def _on_outgoing_message(self, event: Event) -> None:
        """Handle agent responses — display and signal the waiter."""
        if not isinstance(event, OutgoingMessage):
            return

        content = event.content
        if content:
            self._print_agent(content)
            self._response_buffer.append(content)
            # Signal that we received a response
            self._response_event.set()

    async def _on_notification(self, event: Event) -> None:
        """Handle proactive notifications — display inline."""
        if not isinstance(event, Notification):
            return

        urgency = event.urgency if event.urgency else "normal"
        style = _URGENCY_STYLES.get(urgency, _URGENCY_STYLES["normal"])
        bell = "\a" if urgency == "critical" else ""

        timestamp = event.timestamp.strftime("%H:%M:%S")
        prefix = f"[EVION {timestamp}]"

        print(f"{bell}{style}{prefix} {event.title}: {event.body}{_RESET}")

    async def _on_approval_request(self, event: Event) -> None:
        """Handle approval requests — queue for user interaction."""
        if not isinstance(event, ApprovalRequest):
            return

        self._pending_approvals[event.request_id] = event
        await self._approval_queue.put(event)

    async def _on_system_event(self, event: Event) -> None:
        """Handle system events — display as dimmed text."""
        if not isinstance(event, SystemEvent):
            return
        if event.system_type in ("startup", "shutdown"):
            self._print_system(f"{event.system_type}: {event.details}")

    # -- Approval handling ----------------------------------------------------

    async def _process_pending_approvals(self) -> None:
        """Process any pending approval requests before the next prompt."""
        while not self._approval_queue.empty():
            try:
                request = self._approval_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

            # Only process if still pending
            if request.request_id not in self._pending_approvals:
                continue

            await self._display_approval_prompt(request)

    async def _display_approval_prompt(self, request: ApprovalRequest) -> None:
        """Show an approval request and get the user's response."""
        risk_style = _RISK_STYLES.get(request.risk_level, _RESET)

        print()
        print(f"\033[1;33m{'='*60}\033[0m")
        print(f"\033[1;33m  APPROVAL REQUIRED\033[0m")
        print(f"\033[1;33m{'='*60}\033[0m")
        print(f"  Tool:     {request.tool_name}")
        print(f"  Category: {request.category}")
        print(f"  Risk:     {risk_style}{request.risk_level}{_RESET}")
        if request.params_summary:
            print(f"  Params:   {request.params_summary}")
        if request.reason:
            print(f"  Reason:   {request.reason}")
        print(f"\033[1;33m{'='*60}\033[0m")
        print()

        # Read user response
        while True:
            try:
                if self._session is not None:
                    answer = await self._session.prompt_async(
                        "Approve? [y/n] ",
                    )
                else:
                    answer = "n"
            except (EOFError, KeyboardInterrupt):
                answer = "n"

            answer = answer.strip().lower()
            if answer in ("y", "yes"):
                approved = True
                break
            elif answer in ("n", "no"):
                approved = False
                break
            else:
                print("  Please enter 'y' or 'n'.")

        # Remove from pending
        self._pending_approvals.pop(request.request_id, None)

        # Publish response and resolve via autonomy gate
        await self._bus.publish(ApprovalResponse(
            source="cli",
            request_id=request.request_id,
            approved=approved,
            responder="cli",
        ))

        # Resolve directly on the autonomy gate if runtime is available
        if self._runtime is not None:
            try:
                gate = self._runtime.autonomy_gate
                gate.resolve_approval(request.request_id, approved)
            except Exception:
                logger.debug("approval_resolve_failed", exc_info=True)

        status = "APPROVED" if approved else "REJECTED"
        color = "\033[32m" if approved else "\033[31m"
        print(f"  {color}{status}{_RESET}")
        print()

    # -- Slash commands -------------------------------------------------------

    async def _handle_slash_command(self, text: str) -> bool:
        """Handle a slash-command.  Returns True if the REPL should exit."""
        parts = text.strip().split(maxsplit=1)
        cmd = parts[0].lower()

        handlers: dict[str, Any] = {
            "/quit": self._handle_quit,
            "/exit": self._handle_quit,
            "/status": self._handle_status,
            "/tools": self._handle_tools,
            "/watchers": self._handle_watchers,
            "/memory": self._handle_memory,
            "/profile": self._handle_profile,
            "/proposals": self._handle_proposals,
            "/trust": self._handle_trust,
            "/help": self._handle_help,
        }

        handler = handlers.get(cmd)
        if handler is None:
            self._print_system(f"Unknown command: {cmd}. Type /help for available commands.")
            return False

        result = await handler()
        return result is True  # only /quit returns True

    async def _handle_quit(self) -> bool:
        """Graceful shutdown."""
        self._print_system("Shutting down...")
        self._running = False
        if self._runtime is not None:
            self._runtime.request_shutdown()
        return True

    async def _handle_status(self) -> None:
        """Show runtime status."""
        uptime = time.monotonic() - self._start_time
        hours, remainder = divmod(int(uptime), 3600)
        minutes, seconds = divmod(remainder, 60)
        uptime_str = f"{hours}h {minutes}m {seconds}s"

        print()
        print(f"\033[1m  Evion Status\033[0m")
        print(f"  {'─'*40}")
        print(f"  Uptime:    {uptime_str}")

        if self._runtime is not None:
            try:
                tools = await self._runtime.tools.get_available_tools()
                print(f"  Tools:     {len(tools)} available")
            except Exception:
                print("  Tools:     (unavailable)")

            try:
                servers = self._runtime.tools.registry.servers
                connected = self._runtime.tools.mcp_client.connected_servers
                print(f"  MCP:       {len(connected)}/{len(servers)} servers connected")
            except Exception:
                pass

            try:
                gate = self._runtime.autonomy_gate
                print(f"  Autonomy:  {'enabled' if gate.enabled else 'disabled'}")
            except Exception:
                pass

        print()

    async def _handle_tools(self) -> None:
        """List available tools."""
        if self._runtime is None:
            self._print_system("Runtime not available.")
            return

        try:
            tools = await self._runtime.tools.get_available_tools()
        except Exception:
            self._print_system("Could not retrieve tools.")
            return

        print()
        print(f"\033[1m  Available Tools ({len(tools)})\033[0m")
        print(f"  {'─'*40}")
        for t in tools:
            name = t.name if hasattr(t, "name") else str(t)
            desc = ""
            if hasattr(t, "description") and t.description:
                desc = f" — {t.description[:60]}"
            print(f"  • {name}{desc}")
        if not tools:
            print("  (none)")
        print()

    async def _handle_watchers(self) -> None:
        """List active watchers (placeholder — watchers not yet implemented)."""
        print()
        print(f"\033[1m  Active Watchers\033[0m")
        print(f"  {'─'*40}")
        print("  (no watchers configured)")
        print()

    async def _handle_memory(self) -> None:
        """Show memory statistics."""
        print()
        print(f"\033[1m  Memory Statistics\033[0m")
        print(f"  {'─'*40}")

        if self._runtime is None:
            self._print_system("Runtime not available.")
            return

        try:
            ep_count = await self._runtime.episodic.count()
            print(f"  Episodic:    {ep_count} entries")
        except Exception:
            print("  Episodic:    (unavailable)")

        try:
            facts = await self._runtime.semantic.get_all_facts()
            print(f"  Semantic:    {len(facts)} facts")
        except Exception:
            print("  Semantic:    (unavailable)")

        try:
            procs = await self._runtime.procedural.get_all_procedures()
            print(f"  Procedural:  {len(procs)} procedures")
        except Exception:
            print("  Procedural:  (unavailable)")

        print()

    async def _handle_profile(self) -> None:
        """Show current user profile."""
        if self._runtime is None:
            self._print_system("Runtime not available.")
            return

        try:
            profile = self._runtime.profile_manager.profile
        except Exception:
            self._print_system("Profile not available.")
            return

        try:
            print()
            print(f"\033[1m  User Profile\033[0m")
            print(f"  {'─'*40}")
            print(f"  Name:       {profile.name or '(not set)'}")
            print(f"  Timezone:   {profile.timezone or '(not set)'}")
            print(f"  Language:   {profile.language or '(not set)'}")
            print(f"  Location:   {profile.location or '(not set)'}")
            print(f"  Style:      {profile.response_style or '(not set)'}")

            if profile.topics_of_interest:
                print(f"  Topics:     {', '.join(profile.topics_of_interest[:5])}")
            if profile.custom:
                print(f"  Custom:     {len(profile.custom)} entries")
            print()
        except Exception:
            self._print_system("Error reading profile fields.")

    async def _handle_proposals(self) -> None:
        """List pending tool proposals."""
        if self._runtime is None:
            self._print_system("Runtime not available.")
            return

        try:
            builder = self._runtime.tools.builder
            proposals = builder.proposals
        except Exception:
            self._print_system("Tool builder not available.")
            return

        print()
        print(f"\033[1m  Pending Proposals ({len(proposals)})\033[0m")
        print(f"  {'─'*40}")
        for pid, p in proposals.items():
            name = getattr(p, "name", pid)
            status = getattr(p, "status", "unknown")
            print(f"  • {name} [{status}]")
        if not proposals:
            print("  (none)")
        print()

    async def _handle_trust(self) -> None:
        """Show autonomy trust levels."""
        if self._runtime is None:
            self._print_system("Runtime not available.")
            return

        try:
            gate = self._runtime.autonomy_gate
            summary = gate.get_trust_summary()
        except Exception:
            self._print_system("Autonomy gate not available.")
            return

        print()
        print(f"\033[1m  Autonomy Trust Levels\033[0m")
        print(f"  {'─'*40}")
        for cat, level in sorted(summary.items()):
            bar_len = int(level * 20)
            bar = "█" * bar_len + "░" * (20 - bar_len)
            print(f"  {cat:<14} {bar} {level:.2f}")
        print()

    async def _handle_help(self) -> None:
        """Show available slash-commands."""
        print()
        print(f"\033[1m  Available Commands\033[0m")
        print(f"  {'─'*40}")
        print("  /status     — Show runtime status")
        print("  /tools      — List available tools")
        print("  /watchers   — List active watchers")
        print("  /memory     — Show memory statistics")
        print("  /profile    — Show user profile")
        print("  /proposals  — List pending tool proposals")
        print("  /trust      — Show autonomy trust levels")
        print("  /help       — Show this help")
        print("  /quit       — Graceful shutdown")
        print()
        print("  Everything else is sent to the agent as natural language.")
        print()

    # -- Display helpers ------------------------------------------------------

    def _print_banner(self) -> None:
        """Print the startup banner."""
        print()
        print(f"\033[1;36m  ╔══════════════════════════════════════╗\033[0m")
        print(f"\033[1;36m  ║          Evion Assistant             ║\033[0m")
        print(f"\033[1;36m  ╚══════════════════════════════════════╝\033[0m")
        print(f"\033[2m  Type naturally to chat. /help for commands.\033[0m")
        print()

    @staticmethod
    def _print_agent(text: str) -> None:
        """Print an agent response with markdown-lite rendering."""
        lines = text.split("\n")
        in_code_block = False

        for line in lines:
            if line.strip().startswith("```"):
                in_code_block = not in_code_block
                if in_code_block:
                    print(f"\033[2m  ┌{'─'*40}\033[0m")
                else:
                    print(f"\033[2m  └{'─'*40}\033[0m")
                continue

            if in_code_block:
                print(f"\033[36m  │ {line}\033[0m")
                continue

            # Bold: **text**
            rendered = line
            while "**" in rendered:
                start = rendered.index("**")
                end = rendered.find("**", start + 2)
                if end == -1:
                    break
                bold_text = rendered[start + 2:end]
                rendered = rendered[:start] + f"\033[1m{bold_text}\033[0m" + rendered[end + 2:]

            # Inline code: `text`
            while "`" in rendered:
                start = rendered.index("`")
                end = rendered.find("`", start + 1)
                if end == -1:
                    break
                code_text = rendered[start + 1:end]
                rendered = rendered[:start] + f"\033[36m{code_text}\033[0m" + rendered[end + 1:]

            # List items
            stripped = rendered.strip()
            if stripped.startswith("- ") or stripped.startswith("* "):
                rendered = f"  • {stripped[2:]}"

            print(f"  {rendered}")

        print()

    @staticmethod
    def _print_system(text: str) -> None:
        """Print a system message (dimmed)."""
        print(f"\033[2m  [{text}]\033[0m")
