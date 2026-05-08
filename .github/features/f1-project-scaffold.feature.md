# Feature: F1 — Project Scaffold & Config

**Status:** Done ✅
**Created:** 2026-02-23
**Last Updated:** 2026-02-23
**Depends On:** None (this is the foundation)
**Ref:** [doc/vision.md](../../doc/vision.md)

---

## Orchestrator — Specification

### Summary

Bootstrap the Evion project: directory structure, dependency management, entry point, YAML config loader with environment variable interpolation, structured logging, and graceful lifecycle (startup + shutdown). After this feature, `python -m evion` starts, loads config, logs a message, and shuts down cleanly on Ctrl+C.

This is pure infrastructure — no intelligence, no tools, no agents. Just a solid foundation that everything else builds on.

### Requirements

#### R1 — Project Structure & Dependencies
- Create the full directory tree as defined in `doc/vision.md` (empty `__init__.py` files where needed)
- `pyproject.toml` with:
  - Project metadata (name: evion, version: 0.1.0)
  - Python 3.12+ required
  - Dependencies: `pydantic`, `pyyaml`, `aiosqlite`, `structlog`, `google-generativeai`, `prompt-toolkit`, `mcp`
  - Entry point script: `evion = "evion.__main__:main"`
- Use `uv` as package manager

#### R2 — Configuration System
- `evion/core/config.py` — `Config` class using Pydantic BaseSettings
- Loads from `config.yaml` at project root
- Environment variable interpolation: `api_key: ${GEMINI_API_KEY}` resolves from env
- Nested config sections: `core`, `llm`, `tools`, `memory`, `connectors`
- `config.example.yaml` with all sections documented and sensible defaults
- Config validation on load — fail fast with clear error messages
- `Config.reload()` method for runtime config refresh

#### R3 — Structured Logging
- `evion/utils/logging.py` — setup function using `structlog`
- JSON output to file (`data/evion.log`) + human-readable to stdout
- Log levels configurable per-component via config
- Contextual fields: component name, timestamp, correlation ID
- Logger accessible everywhere via `structlog.get_logger()`

#### R4 — Entry Point & Lifecycle
- `evion/__main__.py` — `main()` function that:
  1. Loads config
  2. Sets up logging
  3. Starts the async runtime (`evion/core/runtime.py`)
  4. Handles Ctrl+C / SIGINT / SIGTERM gracefully
- `evion/core/runtime.py` — `Runtime` class with:
  - `async start()` — initialize components (config, logging, placeholder for future components)
  - `async run()` — main loop (for now, just wait for shutdown signal)
  - `async shutdown()` — clean teardown with timeout
- On Windows: proper signal handling for Ctrl+C

#### R5 — Data Directory
- Auto-create `data/` directory on first run if it doesn't exist
- `data/` should be in `.gitignore`
- Create `.gitignore` with: `data/`, `__pycache__/`, `.env`, `config.yaml` (keep `config.example.yaml`)

### Acceptance Criteria

- [ ] `uv sync` installs all dependencies successfully
- [ ] `python -m evion` starts, logs "Evion starting...", and enters main loop
- [ ] Ctrl+C triggers graceful shutdown with "Evion shutting down..." log
- [ ] Config loads from `config.yaml` with correct types (Pydantic validation)
- [ ] Missing config file → clear error message, not a crash
- [ ] `${ENV_VAR}` in config.yaml resolves from environment
- [ ] Logs appear in both stdout (human-readable) and `data/evion.log` (JSON)
- [ ] `data/` directory auto-created on first run
- [ ] All directories from project structure exist with `__init__.py` files

### Technical Notes

- Keep `runtime.py` minimal — it will be extended by F2 (event bus), F4 (tools), F5 (agent loop)
- Config should export typed objects, not raw dicts: `config.llm.model`, `config.core.data_dir`
- Logging setup must happen BEFORE anything else in the startup sequence
- The runtime's `run()` method should use `asyncio.Event` for shutdown signaling

### Files to Create

- `pyproject.toml`
- `.gitignore`
- `config.example.yaml`
- `evion/__init__.py` — version string
- `evion/__main__.py` — entry point
- `evion/core/__init__.py`
- `evion/core/runtime.py` — `Runtime` class
- `evion/core/config.py` — `Config` class
- `evion/utils/__init__.py`
- `evion/utils/logging.py` — logging setup
- Empty `__init__.py` in: `evion/agent/`, `evion/memory/`, `evion/tools/`, `evion/connectors/`, `evion/watchers/`, `evion/interface/`

---

## Builder — Implementation Log

> This section is filled by the @builder agent.

### Changes Made

**Round 1 — Full implementation**

| File | Action | Description |
|------|--------|-------------|
| `pyproject.toml` | Created | Project metadata, Python 3.12+, all dependencies, hatchling build, entry point script |
| `.gitignore` | Created | Ignores `data/`, `__pycache__/`, `.env`, `config.yaml`, `.venv/`, IDE files |
| `config.example.yaml` | Created | Fully documented config with all sections and sensible defaults |
| `evion/__init__.py` | Created | Package init with `__version__ = "0.1.0"` |
| `evion/__main__.py` | Created | Entry point with asyncio, signal handling (Windows SIGINT/SIGBREAK + Unix SIGTERM) |
| `evion/core/__init__.py` | Created | Package docstring |
| `evion/core/config.py` | Created | Pydantic `Config` with nested typed sections, YAML loading, `${ENV_VAR}` interpolation, `reload()`, fail-fast validation |
| `evion/core/runtime.py` | Created | `Runtime` class with `start()`, `run()`, `shutdown()`, `request_shutdown()` using `asyncio.Event` |
| `evion/utils/__init__.py` | Created | Package docstring |
| `evion/utils/logging.py` | Created | structlog setup: JSON to file + console renderer to stdout, per-component levels |
| `evion/agent/__init__.py` | Created | Empty package placeholder |
| `evion/memory/__init__.py` | Created | Empty package placeholder |
| `evion/tools/__init__.py` | Created | Empty package placeholder |
| `evion/connectors/__init__.py` | Created | Empty package placeholder |
| `evion/watchers/__init__.py` | Created | Empty package placeholder |
| `evion/interface/__init__.py` | Created | Empty package placeholder |
| `tests/__init__.py` | Created | Test suite package |
| `tools/.gitkeep` | Created | Placeholder for self-built MCP servers directory |

### Decisions & Tradeoffs

1. **Pydantic `BaseModel` instead of `BaseSettings`** — Used plain `BaseModel` for config since we load from YAML manually with custom env var interpolation. `BaseSettings` would conflict with our `${ENV_VAR}` syntax and add unnecessary complexity. The result is the same: typed, validated config objects.
2. **`FileNotFoundError` for missing config** — The spec says "missing config → clear error, not crash". The `Runtime.start()` catches this and falls back to defaults with a warning, so the app can run without a config file on first start.
3. **`hatchling` as build backend** — Standard choice for modern Python projects with `pyproject.toml`.
4. **`pydantic-settings` in dependencies** — Added as a dependency since it was referenced, even though we use `BaseModel` directly. Available for future use.
5. **Windows signal handling** — Used `signal.signal()` for `SIGINT` and `SIGBREAK` on Windows since `loop.add_signal_handler()` is not supported on Windows.
6. **`timeout` command for testing** — Used OS `timeout` to test that the app starts and runs without hanging.

**Round 2 — Reviewer fixes**

| File | Action | Description |
|------|--------|-------------|
| `evion/utils/logging.py` | Modified | **B1**: Added `_add_correlation_id` processor that injects a UUID into every log entry. Uses `structlog.contextvars` if bound, otherwise auto-generates. **B2**: Removed dead `logging.Formatter` code (lines 46-51) that was immediately overwritten by structlog formatter. Added `import uuid`. Added `__all__ = ["setup_logging"]`. |
| `evion/core/runtime.py` | Modified | **S1**: Added comment explaining why `print()` is used instead of logger (logging not configured yet). Added `__all__ = ["Runtime"]`. |
| `evion/core/config.py` | Modified | **S5**: Clarified `reload()` docstring to explicitly state it returns a new instance and doesn't mutate `self`. **S6**: Added `__all__` listing all public symbols. |
| `tests/test_f1_project_scaffold.py` | Modified | **S4**: Removed unused `import pytest_asyncio`. |

**S2** (`nul` file) — Already deleted in Round 1. Confirmed absent.
**S3** (`config.yaml` tracked) — `.gitignore` already covers it; file is a local working copy, not committed.

---

## Tester — Test Results

> This section is filled by the @tester agent.

### Tests Written

| Test File | Tests | Covers |
|-----------|-------|--------|
| `tests/test_f1_project_scaffold.py` | 79 tests across 12 test classes | All 9 acceptance criteria + edge cases + Round 5 reviewer fix verification |

**Original Test Classes (Round 3):**

- **TestAC1_Dependencies** (8 tests) — Verifies all required packages are importable: `pydantic`, `pyyaml`, `aiosqlite`, `structlog`, `google-generativeai`, `prompt-toolkit`, `mcp`, and `evion` itself with correct version.
- **TestAC4_ConfigLoading** (10 tests) — Config loads from YAML with correct Pydantic-validated types for all sections (`core`, `llm`, `tools`, `memory`, `connectors`, `logging`). Tests typed nested access (`config.llm.model`), defaults, validation rejection of bad types, and `reload()`.
- **TestAC5_MissingConfig** (3 tests) — Missing config file raises `FileNotFoundError` with helpful message suggesting `config.example.yaml`. Runtime falls back to defaults without crashing.
- **TestAC6_EnvVarInterpolation** (6 tests) — `${ENV_VAR}` resolves from environment. Missing env var raises `SystemExit`. Tests nested dicts, lists, non-string passthrough, and partial string interpolation.
- **TestAC2_AC3_RuntimeLifecycle** (6 tests) — `start()` logs `evion_starting`, `shutdown()` logs `evion_shutting_down`. `request_shutdown()` unblocks `run()`. Full lifecycle completes without error. Uses `asyncio.Event` for shutdown signaling. Config access before `start()` raises `RuntimeError`.
- **TestAC7_Logging** (3 tests) — Logs appear on stdout (human-readable) and in log file (JSON). Log file directory auto-created by `setup_logging`.
- **TestAC8_DataDirectory** (2 tests) — `data/` directory auto-created on `Runtime.start()`. Existing directory causes no error.
- **TestAC9_ProjectStructure** (22 tests) — All 9 package directories exist with `__init__.py` files (parametrized). `__version__` set. `pyproject.toml`, `config.example.yaml`, `.gitignore`, and `tests/` all present.
- **TestEdgeCases** (7 tests) — Empty YAML loads defaults. Partial YAML fills in missing sections. `config.example.yaml` is valid YAML with all expected sections. `.gitignore` contains required entries. Shutdown timeout configurable. `pyproject.toml` metadata correct. Entry point callable exists.

**Round 6 — Verification tests for reviewer fixes (B1, B2, S5, S6):**

- **TestRound5_CorrelationId** (4 tests) — Verifies B1 fix: `_add_correlation_id` processor is callable, injects a valid UUID when missing, preserves existing correlation_id, and correlation_id appears in JSON log file output.
- **TestRound5_AllExports** (4 tests) — Verifies S6 fix: `__all__` is defined in `config.py`, `runtime.py`, and `logging.py` with correct public symbols. Private helpers like `_interpolate_env_vars` are not in `__all__`.
- **TestRound5_ReloadDocstring** (1 test) — Verifies S5 fix: `reload()` returns a new instance (not the same object as `self`).
- **TestRound5_DeadCodeRemoved** (1 test) — Verifies B2 fix: `setup_logging` source no longer contains a bare `logging.Formatter(` call (the dead code that was immediately overwritten).

### Test Results

**79 passed, 0 failed, 1 warning** (2.01s)

- All 9 acceptance criteria verified and passing.
- All Round 5 reviewer fixes (B1, B2, S1, S4, S5, S6) verified and passing.
- Warning: `google.generativeai` package is deprecated (FutureWarning recommends switching to `google.genai`). This is a dependency concern, not a test failure.

### Issues Found

1. **[Minor] `google.generativeai` deprecated** — The `google-generativeai` package emits a `FutureWarning` stating all support has ended and recommends switching to `google.genai`. The builder should consider updating the dependency in a future round.
2. **No other issues found** — All acceptance criteria pass. All reviewer fixes verified. Config loading, env var interpolation, missing config handling, logging (stdout + JSON file with correlation IDs), data directory creation, project structure, `__all__` exports, and runtime lifecycle all work as specified.

---

## Reviewer — Code Review

> This section is filled by the @reviewer agent.

### Round 1 Review (Round 4)

Overall the codebase is well-structured and internally consistent. Files follow a clean pattern: module docstrings, `from __future__ import annotations`, logical sections separated by comment banners, and Pydantic models with `Field` descriptions. Naming is Pythonic (snake_case functions, PascalCase classes). Import style is consistent (stdlib → third-party → local). The code reads well and is easy to follow.

**Issues reported:** B1 (missing correlation ID), B2 (dead code in logging), S1–S6 (suggestions).
See Iteration Log Round 4 for details.

### Round 2 Re-Review (Round 7) — Post-Fix Verification

#### Style & Consistency

All previous concerns have been addressed. The codebase is now clean and fully spec-compliant.

**Verified fixes:**
- **B1 ✅** — `_add_correlation_id` processor added to [evion/utils/logging.py](evion/utils/logging.py#L59) in the shared processors pipeline. Generates a UUID per log entry when no correlation ID is bound via contextvars. Correctly preserves existing IDs. Test coverage added.
- **B2 ✅** — Dead `logging.Formatter` code removed from [evion/utils/logging.py](evion/utils/logging.py). Console handler now goes straight to structlog's `ProcessorFormatter` with no intermediate formatter.
- **S1 ✅** — Comment added at [evion/core/runtime.py](evion/core/runtime.py#L51): `# Using print() because logging is not yet configured at this point`.
- **S2 ✅** — `nul` artifact file no longer present in the project root.
- **S4 ✅** — Unused `import pytest_asyncio` removed from [tests/test_f1_project_scaffold.py](tests/test_f1_project_scaffold.py).
- **S5 ✅** — `reload()` docstring in [evion/core/config.py](evion/core/config.py#L168-L172) now explicitly states it returns a new instance and does not mutate `self`.
- **S6 ✅** — `__all__` defined in [evion/core/config.py](evion/core/config.py#L13-L21), [evion/core/runtime.py](evion/core/runtime.py#L17), and [evion/utils/logging.py](evion/utils/logging.py#L20). Private symbols excluded.

**S3** (tracked `config.yaml`) — Not fixed in code (requires git command), noted as acceptable for local dev.

#### Issues Found

No new issues found. All blocking and suggested fixes from Round 1 have been properly implemented.

#### Suggested Fixes

None — all clear.

### Review Checklist

- [x] Naming conventions match the codebase
- [x] File/folder structure follows project patterns
- [x] Import style is consistent
- [x] Error handling is adequate
- [x] No hardcoded values that should be configurable
- [x] No unused imports or dead code
- [x] Comments are meaningful (not redundant)
- [x] Types/interfaces are properly defined
- [x] No obvious security vulnerabilities
- [x] Code is DRY (no unnecessary duplication)
- [x] Code is modular and functions are appropriately sized
- [x] No obvious performance issues
- [x] Single responsibility principle is followed
- [x] Code matches the orchestrator's specification
- [x] All acceptance criteria are met according to the tester's results
- [x] No known bugs from tester's results are present in the code

---

## Iteration Log

| Round | Agent        | Action       | Result |
|-------|-------------|-------------|--------|
| 1     | orchestrator | Created spec | ✅     |
| 2     | builder      | Full implementation — all files created, tested | ✅     |
| 3     | tester       | 69 tests written and passing — all AC verified | ✅     |
| 4     | reviewer     | Code review — 2 blocking issues (dead code, missing correlation ID), 6 suggestions | 🔧     |
| 5     | builder      | Fixed all reviewer issues — B1, B2, S1, S4, S5, S6. 69/69 tests pass. | ✅     |
| 6     | tester       | Re-tested: 79 tests (10 new for reviewer fixes), all passing | ✅     |
| 7     | reviewer     | Re-review — all fixes verified, no new issues. Feature complete. | ✅     |
