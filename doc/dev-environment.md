# Dev Environment Guide

> **Audience:** All agents (builder, tester, reviewer) and human contributors.  
> **Purpose:** Eliminate guesswork about terminal, packages, and running code.

---

## System Facts

| Component       | Value                                            |
|-----------------|--------------------------------------------------|
| OS              | Windows 11 (MINGW64 / Git Bash in VS Code)       |
| Shell           | `/usr/bin/bash` (Git Bash, **not** native cmd/PowerShell) |
| Python          | 3.14.0 (global at `C:\Python314`)                |
| Package Manager | **`uv` (v0.10+)** — installed at `~/.local/bin/uv` |
| Virtual Env     | `.venv/` (managed by uv, **never** manually activate) |
| Build System    | hatchling                                        |
| Project Root    | `C:\Users\abdux\OneDrive\Desktop\evion`          |

---

## Critical Rules

### 1. NEVER use `pip` directly

`pip` in this shell resolves to the **global** Python (`C:\Python314\Scripts\pip`), NOT the venv.  
Even with the venv activated, `pip install X` will install to the **global** site-packages.

```bash
# ❌ WRONG — installs globally, pollutes system
pip install some-package

# ❌ WRONG — same problem  
pip3 install some-package

# ✅ CORRECT — always use uv
uv add some-package
```

### 2. ALWAYS use `uv` for everything

`uv` manages the venv, lockfile, and all dependency resolution. It's the single source of truth.

```bash
# Add a production dependency
uv add some-package

# Add a dev-only dependency (testing, linting, etc.)
uv add --dev some-package

# Remove a dependency
uv remove some-package

# Sync venv to match pyproject.toml + uv.lock (after git pull, etc.)
uv sync

# Run ANY command inside the project venv
uv run python some_script.py
uv run pytest
uv run evion
```

### 3. NEVER manually activate the venv

You don't need `source .venv/Scripts/activate`. Use `uv run` instead.  
`uv run` automatically uses the project's venv without activation.

```bash
# ❌ WRONG — fragile, pip still points to global
source .venv/Scripts/activate
python -m pytest

# ✅ CORRECT — uv handles everything
uv run pytest
uv run python -c "import evion; print('works')"
```

### 4. PATH setup for uv

uv is installed at `~/.local/bin/uv`. If a new terminal doesn't find it:

```bash
source $HOME/.local/bin/env
```

This is already in the shell profile, but if a fresh terminal reports "uv: command not found", run that line first.

---

## Common Workflows

### Starting fresh (clone → run)

```bash
git clone <repo>
cd evion
uv sync          # Creates .venv, installs all deps from lockfile
uv run evion     # Run the app
```

### Adding a new dependency

```bash
# Production dependency (goes in [project.dependencies])
uv add httpx

# Dev dependency (goes in [dependency-groups] dev)
uv add --dev pytest ruff

# This automatically:
# 1. Updates pyproject.toml
# 2. Resolves and updates uv.lock
# 3. Installs into .venv
```

### Running tests

```bash
uv run pytest                       # All tests
uv run pytest tests/test_bus.py     # Specific file
uv run pytest -x -v                 # Stop on first failure, verbose
```

### Running linter / formatter

```bash
uv run ruff check .                 # Lint
uv run ruff format .                # Format
```

### Running the app

```bash
uv run evion                        # Uses the entry point from pyproject.toml
uv run python -m evion              # Alternative
```

### Running a one-off script

```bash
uv run python scripts/whatever.py
uv run python -c "from evion.core import bus; print(bus)"
```

---

## Project Structure (dependency-related)

```
evion/
├── pyproject.toml       # Dependencies, metadata, build config
├── uv.lock              # Exact locked versions (committed to git)
├── .venv/               # Virtual environment (gitignored, recreated by `uv sync`)
├── .python-version      # Python version pin (if present)
├── evion/               # Source code
└── tests/               # Test code
```

### pyproject.toml dependency sections

```toml
[project]
dependencies = [
    # Production deps only — what the app needs to run
    "pydantic>=2.0",
    "aiosqlite>=0.20",
    # ...
]

[dependency-groups]
dev = [
    # Dev/test deps — never shipped
    "pytest>=8.0",
    "pytest-asyncio>=0.24",
    "ruff>=0.8",
]
```

---

## Troubleshooting

### "uv: command not found"
```bash
source $HOME/.local/bin/env
```

### "pip install went to wrong place"
Already happened. If you see packages in `C:\Python314\Lib\site-packages` that shouldn't be there:
```bash
# Clean up from global (use the GLOBAL pip path explicitly)
/c/Python314/Scripts/pip uninstall package-name

# Then install correctly
uv add package-name
```

### "Module not found" when running with `python`
You're using the wrong Python. Use `uv run python` instead of bare `python`.

### Venv seems corrupted or out of sync
```bash
rm -rf .venv
uv sync
```

---

## For AI Agents — Cheat Sheet

When you need to:

| Task                        | Command                              |
|-----------------------------|--------------------------------------|
| Install a package           | `uv add package-name`               |
| Install dev package         | `uv add --dev package-name`         |
| Run Python code             | `uv run python -c "..."`            |
| Run a script                | `uv run python path/to/script.py`   |
| Run tests                   | `uv run pytest`                     |
| Run the app                 | `uv run evion`                      |
| Check installed packages    | `uv pip list`                       |
| Sync after pyproject change | `uv sync`                           |
| Format code                 | `uv run ruff format .`              |
| Lint code                   | `uv run ruff check .`               |

**Remember:** If `uv` isn't found, run `source $HOME/.local/bin/env` first.  
**Never** use `pip`, `pip3`, `python -m pip`, or manual venv activation.
