"""Post-task self-reflection for the Evion agent.

After ADK completes a task, this module runs a lightweight meta-evaluation:
- Did the agent actually solve the problem?
- Confidence score.
- Issues encountered.
- Learnings extracted.

If the task is not solved and retries remain, the agent re-sends with
reflection context.  This is separate from ADK's internal ReAct loop.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from pydantic import BaseModel, Field

__all__ = ["ReflectionResult", "run_reflection", "format_reflection_context"]

logger = structlog.get_logger("evion.agent.reflection")


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class ReflectionResult(BaseModel):
    """Output of a single reflection evaluation."""

    solved: bool = Field(default=False, description="Whether the task was solved")
    confidence: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Confidence that the task was solved (0-1)",
    )
    issues: list[str] = Field(
        default_factory=list,
        description="Issues encountered during the task",
    )
    learning: str = Field(
        default="",
        description="Key learning or procedural knowledge extracted",
    )
    raw_response: str = Field(
        default="",
        description="Raw LLM response for the reflection",
    )


# ---------------------------------------------------------------------------
# Reflection prompt
# ---------------------------------------------------------------------------

_REFLECTION_PROMPT = """\
You are evaluating whether a task was completed successfully.

## Original Task
{task}

## Agent Response
{response}

## Instructions
Evaluate the response and output **only** valid JSON with these fields:
{{
  "solved": true/false,
  "confidence": 0.0 to 1.0,
  "issues": ["list of issues if any"],
  "learning": "key takeaway or procedure learned"
}}

Be honest. If the response doesn't actually solve the task, say so.
"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def run_reflection(
    *,
    task: str,
    response: str,
    llm_call: Any | None = None,
) -> ReflectionResult:
    """Run a reflection evaluation on a completed task.

    If an ``llm_call`` coroutine factory is provided, it will be used
    to make a real LLM call for reflection.  Otherwise a heuristic
    fallback is used (assumes solved if response is non-empty).

    Args:
        task: The original user task/question.
        response: The agent's final response text.
        llm_call: Optional async callable ``(prompt: str) -> str``
                  that calls the LLM for reflection.

    Returns:
        A ``ReflectionResult`` with the evaluation.
    """
    if llm_call is not None:
        return await _reflect_with_llm(task, response, llm_call)

    return _reflect_heuristic(task, response)


def format_reflection_context(result: ReflectionResult) -> str:
    """Format a ReflectionResult as context for the agent's next attempt.

    This string is appended to the instruction when retrying a failed task.

    Args:
        result: The reflection result from the previous attempt.

    Returns:
        A formatted string describing what went wrong.
    """
    parts = ["## Previous Attempt — Reflection"]
    parts.append(f"- Solved: {result.solved}")
    parts.append(f"- Confidence: {result.confidence:.2f}")

    if result.issues:
        parts.append("- Issues:")
        for issue in result.issues:
            parts.append(f"  - {issue}")

    if result.learning:
        parts.append(f"- Learning: {result.learning}")

    parts.append("")
    parts.append("Please try a different approach to solve the original task.")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _reflect_with_llm(
    task: str,
    response: str,
    llm_call: Any,
) -> ReflectionResult:
    """Use an LLM call to evaluate the task completion."""
    prompt = _REFLECTION_PROMPT.format(task=task, response=response)

    try:
        raw = await llm_call(prompt)
        return _parse_reflection_json(raw)
    except Exception:
        logger.warning("reflection_llm_failed", exc_info=True)
        return _reflect_heuristic(task, response)


def _reflect_heuristic(task: str, response: str) -> ReflectionResult:
    """Heuristic fallback — assumes solved if response is non-empty."""
    if not response or not response.strip():
        return ReflectionResult(
            solved=False,
            confidence=0.1,
            issues=["Agent produced an empty response"],
            learning="",
        )

    # Simple heuristic: non-empty response with reasonable length
    confidence = max(0.3, min(0.7, len(response) / 500))
    return ReflectionResult(
        solved=True,
        confidence=round(confidence, 2),
        issues=[],
        learning="",
        raw_response="(heuristic evaluation)",
    )


def _parse_reflection_json(raw: str) -> ReflectionResult:
    """Parse the LLM's JSON response into a ReflectionResult."""
    # Try to extract JSON from the response (may have markdown fences)
    text = raw.strip()
    if "```json" in text:
        text = text.split("```json", 1)[1]
        text = text.split("```", 1)[0]
    elif "```" in text:
        text = text.split("```", 1)[1]
        text = text.split("```", 1)[0]

    try:
        data = json.loads(text.strip())
    except json.JSONDecodeError:
        logger.warning("reflection_json_parse_failed", raw=raw[:200])
        return ReflectionResult(
            solved=False,
            confidence=0.3,
            issues=["Could not parse reflection response"],
            raw_response=raw,
        )

    return ReflectionResult(
        solved=bool(data.get("solved", False)),
        confidence=float(data.get("confidence", 0.5)),
        issues=list(data.get("issues", [])),
        learning=str(data.get("learning", "")),
        raw_response=raw,
    )
