"""Terminal tool — execute shell commands with timeout and audit logging.

Provides subprocess execution with structured results, timeout enforcement,
command blocklist, and full audit trail via the state store.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Any

import structlog
from pydantic import BaseModel, Field

__all__ = ["Terminal", "TerminalResult"]

logger = structlog.get_logger("evion.tools.terminal")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class TerminalResult(BaseModel):
    """Result from a terminal command execution."""

    command: str = Field(description="The command that was executed")
    stdout: str = Field(default="", description="Standard output")
    stderr: str = Field(default="", description="Standard error")
    exit_code: int = Field(default=-1, description="Process exit code")
    timed_out: bool = Field(default=False, description="Whether the command was killed due to timeout")
    duration_ms: int = Field(default=0, description="Execution duration in milliseconds")


# ---------------------------------------------------------------------------
# Default blocklist
# ---------------------------------------------------------------------------

_DEFAULT_BLOCKLIST: list[str] = [
    "rm -rf /",
    "rm -rf /*",
    "format",
    "mkfs",
    "dd if=/dev/zero",
    ":(){ :|:& };:",
    "> /dev/sda",
    "shutdown",
    "reboot",
    "halt",
    "init 0",
    "init 6",
]


# ---------------------------------------------------------------------------
# Terminal
# ---------------------------------------------------------------------------

class Terminal:
    """Execute shell commands asynchronously with timeout and audit logging.

    Usage::

        terminal = Terminal(state_store=store)
        result = await terminal.execute("ls -la")
        print(result.stdout, result.exit_code)
    """

    def __init__(
        self,
        *,
        state_store: Any = None,
        blocklist: list[str] | None = None,
        default_cwd: str | None = None,
        default_timeout: int = 30,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self._state = state_store
        self._blocklist = blocklist if blocklist is not None else list(_DEFAULT_BLOCKLIST)
        self._default_cwd = default_cwd
        self._default_timeout = default_timeout
        self._extra_env = extra_env or {}

    @property
    def blocklist(self) -> list[str]:
        """Return the current command blocklist."""
        return list(self._blocklist)

    def _is_blocked(self, command: str) -> bool:
        """Check if a command matches any blocklist entry."""
        cmd_lower = command.strip().lower()
        for blocked in self._blocklist:
            if blocked.lower() in cmd_lower:
                return True
        return False

    def _build_env(self) -> dict[str, str]:
        """Build environment variables for the subprocess."""
        env = dict(os.environ)
        env.update(self._extra_env)
        return env

    async def execute(
        self,
        command: str,
        *,
        timeout: int | None = None,
        cwd: str | None = None,
    ) -> TerminalResult:
        """Execute a shell command and return structured result.

        Args:
            command: The shell command to execute.
            timeout: Timeout in seconds (default from constructor).
            cwd: Working directory (default from constructor or current dir).

        Returns:
            TerminalResult with stdout, stderr, exit_code, timed_out, duration_ms.
        """
        effective_timeout = timeout if timeout is not None else self._default_timeout
        effective_cwd = cwd or self._default_cwd

        # Check blocklist
        if self._is_blocked(command):
            logger.warning("terminal_blocked_command", command=command)
            result = TerminalResult(
                command=command,
                stderr=f"Command blocked by security policy: {command}",
                exit_code=-1,
                timed_out=False,
                duration_ms=0,
            )
            await self._log_execution(result)
            return result

        logger.info("terminal_execute", command=command, timeout=effective_timeout, cwd=effective_cwd)

        start = time.monotonic()
        timed_out = False

        try:
            process = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=effective_cwd,
                env=self._build_env(),
            )

            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(),
                    timeout=effective_timeout,
                )
            except asyncio.TimeoutError:
                timed_out = True
                process.kill()
                try:
                    stdout_bytes, stderr_bytes = await asyncio.wait_for(
                        process.communicate(), timeout=5,
                    )
                except asyncio.TimeoutError:
                    stdout_bytes, stderr_bytes = b"", b""

            duration_ms = int((time.monotonic() - start) * 1000)
            exit_code = process.returncode if process.returncode is not None else -1

            result = TerminalResult(
                command=command,
                stdout=stdout_bytes.decode("utf-8", errors="replace"),
                stderr=stderr_bytes.decode("utf-8", errors="replace"),
                exit_code=exit_code,
                timed_out=timed_out,
                duration_ms=duration_ms,
            )

        except OSError as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            result = TerminalResult(
                command=command,
                stderr=f"Failed to execute command: {exc}",
                exit_code=-1,
                timed_out=False,
                duration_ms=duration_ms,
            )

        log_fn = logger.warning if timed_out or result.exit_code != 0 else logger.info
        log_fn(
            "terminal_result",
            command=command,
            exit_code=result.exit_code,
            timed_out=result.timed_out,
            duration_ms=result.duration_ms,
        )

        await self._log_execution(result)
        return result

    async def _log_execution(self, result: TerminalResult) -> None:
        """Log the execution to the state store for audit trail."""
        if self._state is None:
            return

        try:
            await self._state.kv_set(
                "terminal_history",
                f"cmd_{uuid.uuid4()}",
                result.model_dump(),
            )
        except Exception:
            logger.warning("terminal_audit_log_failed", command=result.command, exc_info=True)
