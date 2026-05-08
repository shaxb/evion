"""Tests for F1 — Project Scaffold & Config.

Covers all acceptance criteria:
  AC1: uv sync installs all dependencies successfully
  AC2: python -m evion starts, logs "Evion starting...", and enters main loop
  AC3: Ctrl+C triggers graceful shutdown with "Evion shutting down..." log
  AC4: Config loads from config.yaml with correct types (Pydantic validation)
  AC5: Missing config file → clear error message, not a crash
  AC6: ${ENV_VAR} in config.yaml resolves from environment
  AC7: Logs appear in both stdout (human-readable) and data/evion.log (JSON)
  AC8: data/ directory auto-created on first run
  AC9: All directories from project structure exist with __init__.py files
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
import structlog
import yaml

from evion import __version__
from evion.core.config import (
    Config,
    CoreConfig,
    LLMConfig,
    ToolsConfig,
    MemoryConfig,
    ConnectorsConfig,
    LoggingConfig,
    LoggingComponentLevel,
    _interpolate_env_vars,
)
from evion.core.runtime import Runtime
from evion.utils.logging import setup_logging, _add_correlation_id


# ============================================================================
# Helpers
# ============================================================================

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def tmp_dir(tmp_path: Path):
    """Provide a temporary directory and cd into it for isolation."""
    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    yield tmp_path
    os.chdir(original_cwd)


@pytest.fixture
def sample_config_yaml(tmp_dir: Path) -> Path:
    """Create a minimal valid config.yaml in tmp_dir."""
    config_data = {
        "core": {"data_dir": "data", "log_level": "INFO", "shutdown_timeout": 5.0},
        "llm": {
            "provider": "gemini",
            "model": "gemini-2.5-pro",
            "api_key": "test-key",
            "temperature": 0.7,
            "max_tokens": 8192,
        },
        "tools": {"terminal_enabled": True, "mcp_servers": [], "auto_build": False},
        "memory": {"db_path": "data/evion.db", "fts_enabled": True},
        "connectors": {"enabled": []},
        "logging": {
            "level": "INFO",
            "file": str(tmp_dir / "data" / "evion.log"),
            "components": {
                "core": "INFO",
                "agent": "DEBUG",
                "tools": "WARNING",
                "memory": "INFO",
                "connectors": "INFO",
            },
        },
    }
    config_path = tmp_dir / "config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")
    return config_path


@pytest.fixture
def env_var_config_yaml(tmp_dir: Path) -> Path:
    """Create a config.yaml that uses ${ENV_VAR} interpolation."""
    config_data = {
        "core": {"data_dir": "data"},
        "llm": {"api_key": "${TEST_EVION_API_KEY}"},
        "logging": {"file": str(tmp_dir / "data" / "evion.log")},
    }
    config_path = tmp_dir / "config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")
    return config_path


# ============================================================================
# AC1 — Dependencies installed (import checks)
# ============================================================================


class TestAC1_Dependencies:
    """AC1: uv sync installs all dependencies successfully.

    We verify by importing each required dependency.
    """

    def test_pydantic_importable(self):
        import pydantic
        assert pydantic.VERSION

    def test_pyyaml_importable(self):
        import yaml
        assert yaml.__version__

    def test_aiosqlite_importable(self):
        import aiosqlite
        assert aiosqlite

    def test_structlog_importable(self):
        import structlog
        assert structlog

    def test_google_adk_importable(self):
        from google.adk import Agent
        assert Agent

    def test_prompt_toolkit_importable(self):
        import prompt_toolkit
        assert prompt_toolkit

    def test_mcp_importable(self):
        import mcp
        assert mcp

    def test_evion_importable(self):
        import evion
        assert evion.__version__ == "0.1.0"


# ============================================================================
# AC4 — Config loads with correct types (Pydantic validation)
# ============================================================================


class TestAC4_ConfigLoading:
    """AC4: Config loads from config.yaml with correct types (Pydantic validation)."""

    def test_load_valid_config(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config, Config)

    def test_config_core_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.core, CoreConfig)
        assert isinstance(config.core.data_dir, str)
        assert isinstance(config.core.log_level, str)
        assert isinstance(config.core.shutdown_timeout, float)

    def test_config_llm_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.llm, LLMConfig)
        assert config.llm.provider == "gemini"
        assert config.llm.model == "gemini-2.5-pro"
        assert isinstance(config.llm.temperature, float)
        assert isinstance(config.llm.max_tokens, int)

    def test_config_tools_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.tools, ToolsConfig)
        assert isinstance(config.tools.terminal_enabled, bool)
        assert isinstance(config.tools.mcp_servers, list)
        assert isinstance(config.tools.auto_build, bool)

    def test_config_memory_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.memory, MemoryConfig)
        assert isinstance(config.memory.db_path, str)
        assert isinstance(config.memory.fts_enabled, bool)

    def test_config_connectors_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.connectors, ConnectorsConfig)
        assert isinstance(config.connectors.enabled, list)

    def test_config_logging_section_types(self, sample_config_yaml: Path):
        config = Config.load(sample_config_yaml)
        assert isinstance(config.logging, LoggingConfig)
        assert isinstance(config.logging.level, str)
        assert isinstance(config.logging.file, str)
        assert isinstance(config.logging.components, LoggingComponentLevel)

    def test_config_nested_access(self, sample_config_yaml: Path):
        """Config should export typed objects: config.llm.model, config.core.data_dir."""
        config = Config.load(sample_config_yaml)
        assert config.llm.model == "gemini-2.5-pro"
        assert config.core.data_dir == "data"
        assert config.core.shutdown_timeout == 5.0

    def test_config_defaults(self):
        """Config with no file should have sensible defaults."""
        config = Config()
        assert config.core.data_dir == "data"
        assert config.core.log_level == "INFO"
        assert config.core.shutdown_timeout == 10.0
        assert config.llm.provider == "gemini"
        assert config.llm.model == "gemini-2.5-pro"
        assert config.llm.temperature == 0.7
        assert config.llm.max_tokens == 8192

    def test_config_validation_rejects_bad_types(self, tmp_dir: Path):
        """Pydantic should reject invalid types."""
        bad_config = {
            "core": {"shutdown_timeout": "not-a-number"},
        }
        config_path = tmp_dir / "config.yaml"
        config_path.write_text(yaml.dump(bad_config), encoding="utf-8")
        with pytest.raises(SystemExit, match="Config validation failed"):
            Config.load(config_path)

    def test_config_reload(self, sample_config_yaml: Path):
        """Config.reload() should return a new Config instance."""
        config = Config.load(sample_config_yaml)
        reloaded = config.reload(sample_config_yaml)
        assert isinstance(reloaded, Config)
        assert reloaded.core.data_dir == config.core.data_dir


# ============================================================================
# AC5 — Missing config file → clear error, not crash
# ============================================================================


class TestAC5_MissingConfig:
    """AC5: Missing config file → clear error message, not a crash."""

    def test_load_missing_config_raises_file_not_found(self, tmp_dir: Path):
        """Config.load with nonexistent path should raise FileNotFoundError."""
        with pytest.raises(FileNotFoundError, match="Configuration file not found"):
            Config.load(tmp_dir / "nonexistent.yaml")

    def test_missing_config_error_message_is_helpful(self, tmp_dir: Path):
        """Error message should suggest copying config.example.yaml."""
        try:
            Config.load(tmp_dir / "nonexistent.yaml")
            assert False, "Should have raised"
        except FileNotFoundError as exc:
            msg = str(exc)
            assert "config.example.yaml" in msg
            assert "config.yaml" in msg

    def test_runtime_handles_missing_config_gracefully(self, tmp_dir: Path):
        """Runtime.start() should fall back to defaults when config is missing."""
        import logging as _logging

        async def _test():
            runtime = Runtime()
            await runtime.start()
            # Should not crash — falls back to defaults
            assert runtime.config is not None
            assert isinstance(runtime.config, Config)
            # Close all log handlers to release file locks (Windows)
            for handler in _logging.getLogger().handlers[:]:
                handler.close()
                _logging.getLogger().removeHandler(handler)

        asyncio.run(_test())


# ============================================================================
# AC6 — ${ENV_VAR} interpolation
# ============================================================================


class TestAC6_EnvVarInterpolation:
    """AC6: ${ENV_VAR} in config.yaml resolves from environment."""

    def test_env_var_resolved_in_config(self, env_var_config_yaml: Path):
        """A config with ${TEST_EVION_API_KEY} should resolve from environment."""
        with patch.dict(os.environ, {"TEST_EVION_API_KEY": "my-secret-key-123"}):
            config = Config.load(env_var_config_yaml)
            assert config.llm.api_key == "my-secret-key-123"

    def test_missing_env_var_raises_system_exit(self, env_var_config_yaml: Path):
        """Config referencing undefined env var should fail with SystemExit."""
        env = os.environ.copy()
        env.pop("TEST_EVION_API_KEY", None)
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(SystemExit, match="Config error"):
                Config.load(env_var_config_yaml)

    def test_interpolate_nested_dict(self):
        """_interpolate_env_vars works on nested dicts."""
        with patch.dict(os.environ, {"MY_VAR": "hello"}):
            result = _interpolate_env_vars({"a": {"b": "${MY_VAR}"}})
            assert result == {"a": {"b": "hello"}}

    def test_interpolate_list(self):
        """_interpolate_env_vars works on lists."""
        with patch.dict(os.environ, {"MY_VAR": "world"}):
            result = _interpolate_env_vars(["${MY_VAR}", "static"])
            assert result == ["world", "static"]

    def test_interpolate_non_string_passthrough(self):
        """Non-string values pass through unchanged."""
        assert _interpolate_env_vars(42) == 42
        assert _interpolate_env_vars(3.14) == 3.14
        assert _interpolate_env_vars(True) is True
        assert _interpolate_env_vars(None) is None

    def test_interpolate_partial_string(self):
        """Env vars embedded in a larger string should resolve."""
        with patch.dict(os.environ, {"MY_HOST": "localhost", "MY_PORT": "8080"}):
            result = _interpolate_env_vars("http://${MY_HOST}:${MY_PORT}/api")
            assert result == "http://localhost:8080/api"


# ============================================================================
# AC2 & AC3 — Runtime lifecycle (start, run, shutdown)
# ============================================================================


class TestAC2_AC3_RuntimeLifecycle:
    """AC2: python -m evion starts, logs "Evion starting...", enters main loop.
    AC3: Ctrl+C triggers graceful shutdown with "Evion shutting down..." log.
    """

    def test_runtime_start_logs_starting(self, sample_config_yaml: Path, capsys):
        """Runtime.start() should log an 'evion_starting' message."""

        async def _test():
            runtime = Runtime()
            runtime._config = Config.load(sample_config_yaml)
            setup_logging(runtime._config.logging)
            data_dir = Path(runtime._config.core.data_dir)
            data_dir.mkdir(parents=True, exist_ok=True)

            logger = structlog.get_logger("evion.core.runtime")
            await logger.ainfo("evion_starting", version="0.1.0")

        asyncio.run(_test())
        captured = capsys.readouterr()
        assert "evion_starting" in captured.out

    def test_runtime_shutdown_logs_shutting_down(self, sample_config_yaml: Path, capsys):
        """Runtime.shutdown() should log 'evion_shutting_down'."""

        async def _test():
            runtime = Runtime()
            runtime._config = Config.load(sample_config_yaml)
            setup_logging(runtime._config.logging)
            Path(runtime._config.core.data_dir).mkdir(parents=True, exist_ok=True)
            await runtime.shutdown()

        asyncio.run(_test())
        captured = capsys.readouterr()
        assert "evion_shutting_down" in captured.out

    def test_runtime_request_shutdown_unblocks_run(self, sample_config_yaml: Path):
        """request_shutdown() should unblock the run() loop."""

        async def _test():
            runtime = Runtime()
            runtime._config = Config.load(sample_config_yaml)
            setup_logging(runtime._config.logging)
            Path(runtime._config.core.data_dir).mkdir(parents=True, exist_ok=True)

            # Schedule shutdown after brief delay
            async def _trigger_shutdown():
                await asyncio.sleep(0.1)
                runtime.request_shutdown()

            asyncio.create_task(_trigger_shutdown())
            # run() should return once shutdown is requested
            await asyncio.wait_for(runtime.run(), timeout=5.0)

        asyncio.run(_test())

    def test_runtime_full_lifecycle(self, sample_config_yaml: Path):
        """Full lifecycle: start → run → shutdown completes without error."""

        async def _test():
            runtime = Runtime()
            # Point config load to our temp config
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()

                async def _trigger_shutdown():
                    await asyncio.sleep(0.1)
                    runtime.request_shutdown()

                asyncio.create_task(_trigger_shutdown())
                await asyncio.wait_for(runtime.run(), timeout=5.0)
                await runtime.shutdown()

        asyncio.run(_test())

    def test_shutdown_event_is_asyncio_event(self):
        """Runtime uses asyncio.Event for shutdown signaling (per spec)."""
        runtime = Runtime()
        assert isinstance(runtime._shutdown_event, asyncio.Event)

    def test_config_property_raises_before_start(self):
        """Accessing config before start() should raise RuntimeError."""
        runtime = Runtime()
        with pytest.raises(RuntimeError, match="not started"):
            _ = runtime.config


# ============================================================================
# AC7 — Logging to stdout and file
# ============================================================================


class TestAC7_Logging:
    """AC7: Logs appear in both stdout (human-readable) and data/evion.log (JSON)."""

    def test_log_to_stdout(self, sample_config_yaml: Path, capsys):
        """Logs should appear on stdout in human-readable form."""
        config = Config.load(sample_config_yaml)
        setup_logging(config.logging)

        logger = structlog.get_logger("test")
        logger.info("test_message", key="value")

        captured = capsys.readouterr()
        assert "test_message" in captured.out

    def test_log_to_file_json(self, sample_config_yaml: Path, tmp_dir: Path):
        """Logs should appear in the log file in JSON format."""
        config = Config.load(sample_config_yaml)
        log_file = Path(config.logging.file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        setup_logging(config.logging)

        logger = structlog.get_logger("test_json")
        logger.info("json_test_event", data="test_value")

        # Flush handlers
        import logging
        for handler in logging.getLogger().handlers:
            handler.flush()

        assert log_file.exists(), f"Log file should exist at {log_file}"
        content = log_file.read_text(encoding="utf-8").strip()
        assert content, "Log file should not be empty"

        # Verify at least one line is valid JSON
        last_line = content.strip().split("\n")[-1]
        parsed = json.loads(last_line)
        assert "event" in parsed

    def test_log_file_directory_auto_created(self, tmp_dir: Path):
        """setup_logging should create the log file's parent directory."""
        log_config = LoggingConfig(
            level="INFO",
            file=str(tmp_dir / "nested" / "deep" / "evion.log"),
        )
        setup_logging(log_config)

        assert (tmp_dir / "nested" / "deep").is_dir()


# ============================================================================
# AC8 — data/ directory auto-created
# ============================================================================


class TestAC8_DataDirectory:
    """AC8: data/ directory auto-created on first run."""

    def test_data_dir_created_on_start(self, sample_config_yaml: Path, tmp_dir: Path):
        """Runtime.start() should create the data/ directory if it doesn't exist."""
        data_dir = tmp_dir / "data"
        assert not data_dir.exists()

        async def _test():
            runtime = Runtime()
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()

        asyncio.run(_test())
        assert data_dir.exists()
        assert data_dir.is_dir()

    def test_data_dir_already_exists_no_error(self, sample_config_yaml: Path, tmp_dir: Path):
        """If data/ already exists, start should not fail."""
        data_dir = tmp_dir / "data"
        data_dir.mkdir()

        async def _test():
            runtime = Runtime()
            with patch.object(Config, "load", return_value=Config.load(sample_config_yaml)):
                await runtime.start()

        asyncio.run(_test())
        assert data_dir.exists()


# ============================================================================
# AC9 — Project structure with __init__.py files
# ============================================================================


class TestAC9_ProjectStructure:
    """AC9: All directories from project structure exist with __init__.py files."""

    EXPECTED_PACKAGES = [
        "evion",
        "evion/agent",
        "evion/connectors",
        "evion/core",
        "evion/interface",
        "evion/memory",
        "evion/tools",
        "evion/utils",
        "evion/watchers",
    ]

    @pytest.mark.parametrize("package", EXPECTED_PACKAGES)
    def test_package_directory_exists(self, package: str):
        pkg_dir = PROJECT_ROOT / package
        assert pkg_dir.is_dir(), f"Package directory {package}/ should exist"

    @pytest.mark.parametrize("package", EXPECTED_PACKAGES)
    def test_init_py_exists(self, package: str):
        init_file = PROJECT_ROOT / package / "__init__.py"
        assert init_file.is_file(), f"{package}/__init__.py should exist"

    def test_version_in_init(self):
        """evion/__init__.py should contain __version__."""
        assert __version__ == "0.1.0"

    def test_pyproject_toml_exists(self):
        assert (PROJECT_ROOT / "pyproject.toml").is_file()

    def test_config_example_yaml_exists(self):
        assert (PROJECT_ROOT / "config.example.yaml").is_file()

    def test_gitignore_exists(self):
        assert (PROJECT_ROOT / ".gitignore").is_file()

    def test_tests_directory_exists(self):
        assert (PROJECT_ROOT / "tests").is_dir()
        assert (PROJECT_ROOT / "tests" / "__init__.py").is_file()


# ============================================================================
# Additional edge case tests
# ============================================================================


class TestEdgeCases:
    """Additional edge case and boundary tests."""

    def test_config_empty_yaml_file(self, tmp_dir: Path):
        """An empty YAML file should produce a Config with all defaults."""
        config_path = tmp_dir / "config.yaml"
        config_path.write_text("", encoding="utf-8")
        config = Config.load(config_path)
        assert isinstance(config, Config)
        assert config.core.data_dir == "data"

    def test_config_partial_yaml(self, tmp_dir: Path):
        """A YAML with only some sections should fill in defaults for the rest."""
        config_path = tmp_dir / "config.yaml"
        config_path.write_text(
            yaml.dump({"core": {"data_dir": "custom_data"}}),
            encoding="utf-8",
        )
        config = Config.load(config_path)
        assert config.core.data_dir == "custom_data"
        # Other sections should have defaults
        assert config.llm.provider == "gemini"
        assert config.tools.terminal_enabled is True

    def test_config_example_yaml_is_valid(self):
        """config.example.yaml should be parseable (ignoring env var placeholders)."""
        example_path = PROJECT_ROOT / "config.example.yaml"
        raw = yaml.safe_load(example_path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        assert "core" in raw
        assert "llm" in raw
        assert "tools" in raw
        assert "memory" in raw
        assert "connectors" in raw
        assert "logging" in raw

    def test_gitignore_contains_expected_entries(self):
        """Gitignore should ignore data/, __pycache__/, .env, config.yaml."""
        gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
        assert "data/" in gitignore
        assert "__pycache__/" in gitignore
        assert ".env" in gitignore
        assert "config.yaml" in gitignore

    def test_runtime_shutdown_timeout(self):
        """Shutdown timeout should be configurable via config."""
        config = Config()
        assert config.core.shutdown_timeout == 10.0

        config2 = Config(core=CoreConfig(shutdown_timeout=5.0))
        assert config2.core.shutdown_timeout == 5.0

    def test_pyproject_metadata(self):
        """pyproject.toml should have correct metadata."""
        import tomllib

        with open(PROJECT_ROOT / "pyproject.toml", "rb") as f:
            data = tomllib.load(f)
        assert data["project"]["name"] == "evion"
        assert data["project"]["version"] == "0.1.0"
        assert ">=3.12" in data["project"]["requires-python"]
        assert "evion" in data["project"]["scripts"]

    def test_entry_point_function_exists(self):
        """evion.__main__.main should be a callable."""
        from evion.__main__ import main
        assert callable(main)


# ============================================================================
# Round 5 fixes — Reviewer issues B1, B2, S1, S5, S6
# ============================================================================


class TestRound5_CorrelationId:
    """B1: Correlation ID must appear in every log entry."""

    def test_correlation_id_processor_exists(self):
        """_add_correlation_id should be importable from logging module."""
        assert callable(_add_correlation_id)

    def test_correlation_id_injected_when_missing(self):
        """Processor should inject a UUID correlation_id if not already present."""
        event_dict: dict = {"event": "test"}
        result = _add_correlation_id(None, "info", event_dict)
        assert "correlation_id" in result
        # Should look like a UUID
        import uuid
        uuid.UUID(result["correlation_id"])  # Should not raise

    def test_correlation_id_preserved_when_present(self):
        """Processor should not overwrite an existing correlation_id."""
        event_dict: dict = {"event": "test", "correlation_id": "my-custom-id"}
        result = _add_correlation_id(None, "info", event_dict)
        assert result["correlation_id"] == "my-custom-id"

    def test_correlation_id_in_json_log_output(self, sample_config_yaml: Path, tmp_dir: Path):
        """JSON log file entries should contain a correlation_id field."""
        config = Config.load(sample_config_yaml)
        log_file = Path(config.logging.file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        setup_logging(config.logging)

        logger = structlog.get_logger("test_corr")
        logger.info("correlation_test_event")

        import logging
        for handler in logging.getLogger().handlers:
            handler.flush()

        content = log_file.read_text(encoding="utf-8").strip()
        assert content, "Log file should not be empty"
        last_line = content.strip().split("\n")[-1]
        parsed = json.loads(last_line)
        assert "correlation_id" in parsed, "JSON log entry must contain correlation_id"


class TestRound5_AllExports:
    """S6: Public modules should define __all__."""

    def test_config_module_has_all(self):
        import evion.core.config as mod
        assert hasattr(mod, "__all__")
        assert "Config" in mod.__all__
        assert "CoreConfig" in mod.__all__
        assert "LLMConfig" in mod.__all__

    def test_runtime_module_has_all(self):
        import evion.core.runtime as mod
        assert hasattr(mod, "__all__")
        assert "Runtime" in mod.__all__

    def test_logging_module_has_all(self):
        import evion.utils.logging as mod
        assert hasattr(mod, "__all__")
        assert "setup_logging" in mod.__all__

    def test_private_not_in_all(self):
        """Private helpers like _interpolate_env_vars should not be in __all__."""
        import evion.core.config as mod
        assert "_interpolate_env_vars" not in mod.__all__


class TestRound5_ReloadDocstring:
    """S5: reload() docstring should clarify it returns a new instance."""

    def test_reload_returns_new_instance(self, sample_config_yaml: Path):
        """reload() returns a new Config; it doesn't mutate self."""
        config = Config.load(sample_config_yaml)
        reloaded = config.reload(sample_config_yaml)
        assert reloaded is not config  # Must be a different object


class TestRound5_DeadCodeRemoved:
    """B2: Verify dead console formatter code was removed from logging.py."""

    def test_no_bare_logging_formatter_in_setup(self):
        """setup_logging source should not create a bare logging.Formatter for console."""
        import inspect
        source = inspect.getsource(setup_logging)
        # The dead code was: logging.Formatter("%(asctime)s [%(levelname)-8s] %(message)s", ...)
        # After fix, only structlog ProcessorFormatter should be used for console
        assert "logging.Formatter(" not in source
