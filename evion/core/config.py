"""Configuration system with YAML loading and environment variable interpolation."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError

__all__ = [
    "Config",
    "CoreConfig",
    "LLMConfig",
    "ToolsConfig",
    "MCPServerEntry",
    "MemoryConfig",
    "ProfileConfig",
    "AutonomyConfig",
    "ConnectorsConfig",
    "WatchersConfig",
    "NotificationsConfig",
    "LoggingConfig",
    "LoggingComponentLevel",
    "AgentConfig",
]


# ---------------------------------------------------------------------------
# Environment variable interpolation
# ---------------------------------------------------------------------------

_ENV_VAR_PATTERN = re.compile(r"\$\{([^}]+)\}")


def _interpolate_env_vars(value: Any) -> Any:
    """Recursively resolve ``${ENV_VAR}`` references in config values."""
    if isinstance(value, str):
        def _replacer(match: re.Match) -> str:
            var_name = match.group(1)
            env_value = os.environ.get(var_name)
            if env_value is None:
                raise ValueError(
                    f"Environment variable '{var_name}' referenced in config "
                    f"but not set. Set it or remove the ${{...}} reference."
                )
            return env_value

        return _ENV_VAR_PATTERN.sub(_replacer, value)
    elif isinstance(value, dict):
        return {k: _interpolate_env_vars(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [_interpolate_env_vars(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Config section models
# ---------------------------------------------------------------------------

class CoreConfig(BaseModel):
    """Core runtime settings."""

    data_dir: str = Field(default="data", description="Directory for runtime data")
    log_level: str = Field(default="INFO", description="Default log level")
    shutdown_timeout: float = Field(
        default=10.0, description="Seconds to wait for graceful shutdown"
    )


class LLMConfig(BaseModel):
    """LLM provider settings."""

    provider: str = Field(default="gemini", description="LLM provider name")
    model: str = Field(default="gemini-2.5-pro", description="Model identifier")
    api_key: str = Field(default="", description="API key (use ${GEMINI_API_KEY})")
    temperature: float = Field(default=0.7, description="Sampling temperature")
    max_tokens: int = Field(default=8192, description="Max output tokens")


class MCPServerEntry(BaseModel):
    """Configuration for a single MCP server (in config.yaml)."""

    id: str = Field(description="Unique server identifier")
    name: str = Field(default="", description="Human-friendly name")
    transport: str = Field(default="stdio", description="Transport: stdio or sse")
    command: list[str] = Field(default_factory=list, description="Command to launch (stdio)")
    url: str = Field(default="", description="URL to connect to (SSE)")
    env: dict[str, str] = Field(default_factory=dict, description="Extra env vars")
    auto_connect: bool = Field(default=True, description="Connect on startup")


class ToolsConfig(BaseModel):
    """Tool system settings."""

    terminal_enabled: bool = Field(default=True, description="Allow terminal access")
    terminal_blocklist: list[str] = Field(
        default_factory=list, description="Commands to block (security)"
    )
    terminal_timeout: int = Field(default=30, description="Default terminal timeout (seconds)")
    mcp_servers: list[MCPServerEntry] = Field(
        default_factory=list, description="MCP servers to connect at startup"
    )
    auto_build: bool = Field(
        default=False, description="Allow agent to propose new tools"
    )
    tools_dir: str = Field(default="tools", description="Directory for self-built MCP servers")


class AgentConfig(BaseModel):
    """Agent loop settings."""

    model: str = Field(default="gemini-2.5-pro", description="Gemini model to use")
    temperature: float = Field(default=0.7, description="Sampling temperature")
    max_tokens: int = Field(default=8192, description="Max output tokens")
    max_reflection_retries: int = Field(
        default=3, description="Max reflection retries per task"
    )
    personality: str = Field(
        default="You are helpful, precise, and proactive.",
        description="Base personality prompt",
    )


class MemoryConfig(BaseModel):
    """Memory subsystem settings."""

    db_path: str = Field(default="data/evion.db", description="SQLite database path")
    fts_enabled: bool = Field(default=True, description="Enable full-text search")
    event_retention_days: int = Field(
        default=30, description="Days to keep episodic events before cleanup"
    )
    memory_retention_days: int = Field(
        default=90, description="Days to keep memory records before cleanup"
    )
    max_context_tokens: int = Field(
        default=4000, description="Max tokens for ContextBuilder output"
    )
    stale_procedure_days: int = Field(
        default=30, description="Days of inactivity before a procedure is marked stale"
    )


class ProfileConfig(BaseModel):
    """Optional pre-seeded user profile values.

    These values are used to initialize the user profile on first run,
    avoiding the interactive setup flow.
    """

    name: str = Field(default="", description="User's name")
    timezone: str = Field(default="", description="User's timezone (e.g. 'UTC+5')")
    language: str = Field(default="", description="Preferred language")
    location: str = Field(default="", description="General location")
    response_style: str = Field(
        default="", description="Preferred response style: concise, verbose, balanced"
    )
    communication_style: str = Field(
        default="", description="Communication style: formal, casual, etc."
    )


class AutonomyConfig(BaseModel):
    """Autonomy gate settings."""

    enabled: bool = Field(default=True, description="Enable the autonomy gate")
    approval_timeout: int = Field(
        default=300, description="Seconds to wait for user approval (default 5 min)"
    )
    trust_decay_days: int = Field(
        default=30, description="Days of inactivity before trust starts decaying"
    )
    emergency_categories: list[str] = Field(
        default_factory=lambda: ["financial", "destructive"],
        description="Categories that always require explicit approval",
    )


class ConnectorsConfig(BaseModel):
    """Connector settings."""

    enabled: list[str] = Field(
        default_factory=list, description="Connectors to activate on startup"
    )


class WatchersConfig(BaseModel):
    """Watcher system settings."""

    default_interval: int = Field(
        default=60, description="Default polling interval in seconds"
    )
    max_consecutive_failures: int = Field(
        default=3, description="Pause watcher after N consecutive check failures"
    )


class NotificationsConfig(BaseModel):
    """Notification engine settings."""

    digest_interval: int = Field(
        default=900, description="Low-priority digest interval in seconds (0 to disable)"
    )
    dedup_cooldown: int = Field(
        default=300, description="Deduplication cooldown in seconds"
    )


class LoggingComponentLevel(BaseModel):
    """Per-component log level overrides."""

    core: str = Field(default="INFO")
    agent: str = Field(default="INFO")
    tools: str = Field(default="INFO")
    memory: str = Field(default="INFO")
    connectors: str = Field(default="INFO")


class LoggingConfig(BaseModel):
    """Logging configuration."""

    level: str = Field(default="INFO", description="Global log level")
    file: str = Field(default="data/evion.log", description="Log file path")
    components: LoggingComponentLevel = Field(default_factory=LoggingComponentLevel)


# ---------------------------------------------------------------------------
# Root config
# ---------------------------------------------------------------------------

class Config(BaseModel):
    """Root configuration for Evion — loads from YAML with env interpolation."""

    core: CoreConfig = Field(default_factory=CoreConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    profile: ProfileConfig = Field(default_factory=ProfileConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    connectors: ConnectorsConfig = Field(default_factory=ConnectorsConfig)
    watchers: WatchersConfig = Field(default_factory=WatchersConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    # --- Class methods -------------------------------------------------------

    @classmethod
    def load(cls, path: str | Path = "config.yaml") -> Config:
        """Load config from a YAML file with ``${ENV_VAR}`` interpolation.

        If the file does not exist, returns default config.
        Raises ``SystemExit`` on validation errors for a clean fail-fast.
        """
        config_path = Path(path)
        if not config_path.exists():
            raise FileNotFoundError(
                f"Configuration file not found: {config_path.resolve()}\n"
                f"Copy config.example.yaml to config.yaml and adjust settings."
            )

        raw_text = config_path.read_text(encoding="utf-8")
        raw_data: dict = yaml.safe_load(raw_text) or {}

        try:
            interpolated = _interpolate_env_vars(raw_data)
        except ValueError as exc:
            raise SystemExit(f"Config error: {exc}") from exc

        try:
            return cls.model_validate(interpolated)
        except ValidationError as exc:
            raise SystemExit(
                f"Config validation failed:\n{exc}"
            ) from exc

    def reload(self, path: str | Path = "config.yaml") -> Config:
        """Reload configuration from disk and return a new ``Config`` instance.

        Returns a new instance — the caller is responsible for swapping it in.
        This does not mutate ``self``.
        """
        return self.load(path)
