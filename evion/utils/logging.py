"""Structured logging setup for Evion.

Provides JSON output to file and human-readable output to stdout,
with per-component log levels and contextual fields.
"""

from __future__ import annotations

import logging
import sys
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from evion.core.config import LoggingConfig

__all__ = ["setup_logging"]


def setup_logging(config: LoggingConfig) -> None:
    """Configure structured logging for the entire application.

    Must be called once during startup, before any loggers are used.

    Args:
        config: Logging configuration section from the main config.
    """
    # Ensure the log file directory exists
    log_path = Path(config.file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Map string level to numeric
    level = getattr(logging, config.level.upper(), logging.INFO)

    # --- Standard library root logger (captures third-party logs) -----------
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    # Clear any existing handlers
    root_logger.handlers.clear()

    # Console handler — human-readable
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    root_logger.addHandler(console_handler)

    # File handler — JSON lines
    file_handler = logging.FileHandler(config.file, encoding="utf-8")
    file_handler.setLevel(level)
    root_logger.addHandler(file_handler)

    # --- structlog configuration --------------------------------------------
    shared_processors: list = [
        structlog.contextvars.merge_contextvars,
        _add_correlation_id,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
    ]

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # Formatter for console: human-readable key=value
    console_formatter_sl = structlog.stdlib.ProcessorFormatter(
        processor=structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty()),
        foreign_pre_chain=shared_processors,
    )
    console_handler.setFormatter(console_formatter_sl)

    # Formatter for file: JSON
    file_formatter = structlog.stdlib.ProcessorFormatter(
        processor=structlog.processors.JSONRenderer(),
        foreign_pre_chain=shared_processors,
    )
    file_handler.setFormatter(file_formatter)

    # Apply per-component log levels
    _apply_component_levels(config)


def _add_correlation_id(
    logger: object, method_name: str, event_dict: dict,
) -> dict:
    """Inject a correlation ID into every log entry.

    If a correlation ID has been bound via ``structlog.contextvars``, it is
    already present.  Otherwise a per-event UUID is generated so every log
    line can be traced.
    """
    if "correlation_id" not in event_dict:
        event_dict["correlation_id"] = str(uuid.uuid4())
    return event_dict


def _apply_component_levels(config: LoggingConfig) -> None:
    """Set log levels for individual components based on config."""
    component_map = {
        "core": "evion.core",
        "agent": "evion.agent",
        "tools": "evion.tools",
        "memory": "evion.memory",
        "connectors": "evion.connectors",
    }
    for component, logger_name in component_map.items():
        comp_level_str = getattr(config.components, component, "INFO")
        comp_level = getattr(logging, comp_level_str.upper(), logging.INFO)
        logging.getLogger(logger_name).setLevel(comp_level)
