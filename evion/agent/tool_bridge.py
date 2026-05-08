"""ADK ↔ Evion tool bridge.

Converts Evion ``ToolDefinition`` objects (JSON Schema) into ADK-compatible
Python functions that can be passed to ``Agent(tools=[...])``.

Each bridged function:
1. Receives parameters from ADK (Gemini function calling).
2. Calls ``ToolManager.execute_tool()`` to do the actual work.
3. Returns the result string to ADK so the model can incorporate it.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Callable

import structlog

from evion.tools.manager import ToolExecutionResult, ToolManager
from evion.tools.mcp_client import ToolDefinition

__all__ = ["bridge_tools", "bridge_single_tool"]

logger = structlog.get_logger("evion.agent.tool_bridge")

# Mapping from JSON Schema types to Python type annotations
_JSON_TYPE_MAP: dict[str, type] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "object": dict,
    "array": list,
}


def _sanitize_name(name: str) -> str:
    """Ensure a tool name is a valid Python identifier."""
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    if sanitized and sanitized[0].isdigit():
        sanitized = f"tool_{sanitized}"
    return sanitized or "unnamed_tool"


def _format_result(result: ToolExecutionResult) -> str:
    """Convert a ToolExecutionResult into a string for the LLM."""
    if not result.success:
        return f"Error: {result.error or 'Unknown error'}"

    if result.result is None:
        return "OK (no output)"

    if isinstance(result.result, str):
        return result.result

    try:
        return json.dumps(result.result, indent=2, default=str)
    except (TypeError, ValueError):
        return str(result.result)


def bridge_single_tool(
    tool_def: ToolDefinition,
    manager: ToolManager,
) -> Callable[..., Any]:
    """Create an ADK-compatible async function for a single Evion tool.

    The generated function has:
    - A name matching the tool definition.
    - A docstring from the tool description.
    - Type-hinted parameters derived from the JSON Schema.
    - Calls ``manager.execute_tool()`` under the hood.

    Args:
        tool_def: The Evion ToolDefinition to bridge.
        manager: The ToolManager that will execute the tool.

    Returns:
        An async function suitable for ``Agent(tools=[...])``.
    """
    tool_name = tool_def.name
    schema = tool_def.input_schema
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))

    # Build parameter info for the docstring
    param_docs: list[str] = []
    for pname, pschema in properties.items():
        ptype = pschema.get("type", "string")
        pdesc = pschema.get("description", "")
        req = "(required)" if pname in required else "(optional)"
        param_docs.append(f"    {pname} ({ptype}, {req}): {pdesc}")

    docstring = tool_def.description or f"Execute the {tool_name} tool."
    if param_docs:
        docstring += "\n\nArgs:\n" + "\n".join(param_docs)

    async def _tool_fn(**kwargs: Any) -> str:
        result = await manager.execute_tool(tool_name, kwargs)
        return _format_result(result)

    # Set function metadata for ADK introspection
    _tool_fn.__name__ = _sanitize_name(tool_name)
    _tool_fn.__qualname__ = _sanitize_name(tool_name)
    _tool_fn.__doc__ = docstring

    # Build __annotations__ from JSON Schema so ADK can generate
    # the correct function declaration for Gemini
    annotations: dict[str, Any] = {}
    for pname, pschema in properties.items():
        ptype = pschema.get("type", "string")
        py_type = _JSON_TYPE_MAP.get(ptype, str)
        if pname not in required:
            # Optional parameters get a default
            annotations[pname] = py_type
        else:
            annotations[pname] = py_type
    annotations["return"] = str
    _tool_fn.__annotations__ = annotations

    # Set defaults for optional params
    defaults: dict[str, Any] = {}
    for pname, pschema in properties.items():
        if pname not in required:
            default_val = pschema.get("default")
            if default_val is not None:
                defaults[pname] = default_val
            else:
                # Use a sensible default per type
                ptype = pschema.get("type", "string")
                type_defaults = {
                    "string": "",
                    "integer": 0,
                    "number": 0.0,
                    "boolean": False,
                    "object": {},
                    "array": [],
                }
                defaults[pname] = type_defaults.get(ptype, "")

    if defaults:
        _tool_fn.__kwdefaults__ = defaults

    return _tool_fn


def bridge_tools(
    tool_defs: list[ToolDefinition],
    manager: ToolManager,
) -> list[Callable[..., Any]]:
    """Convert a list of Evion ToolDefinitions into ADK-compatible functions.

    Args:
        tool_defs: Tool definitions from ``ToolManager.get_available_tools()``.
        manager: The ToolManager that executes tools.

    Returns:
        A list of async functions ready for ``Agent(tools=[...])``.
    """
    bridged: list[Callable[..., Any]] = []
    seen_names: set[str] = set()

    for td in tool_defs:
        name = _sanitize_name(td.name)
        if name in seen_names:
            logger.warning("tool_bridge_duplicate_name", name=name, original=td.name)
            continue
        seen_names.add(name)

        try:
            fn = bridge_single_tool(td, manager)
            bridged.append(fn)
            logger.debug("tool_bridged", name=name)
        except Exception:
            logger.warning("tool_bridge_failed", name=td.name, exc_info=True)

    logger.info("tools_bridged", count=len(bridged))
    return bridged
