"""Shared LLM request/response types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class CompletionResult:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)


def tool_from_anthropic_schema(tool: dict[str, Any]) -> ToolDefinition:
    """Convert Anthropic-style tool dict to a provider-neutral definition."""
    return ToolDefinition(
        name=str(tool["name"]),
        description=str(tool.get("description", "")),
        parameters=dict(tool.get("input_schema") or tool.get("parameters") or {}),
    )
