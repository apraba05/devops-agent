"""Helpers for mocking LLM responses in agent tests."""

from __future__ import annotations

from types import SimpleNamespace

from orchestrator.llm.types import CompletionResult, ToolCall


def legacy_mock_to_completion(mock: SimpleNamespace) -> CompletionResult:
    """Convert Anthropic-style mock responses to CompletionResult."""
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for block in mock.content:
        if block.type == "text":
            text_parts.append(block.text)
        elif block.type == "tool_use":
            tool_calls.append(
                ToolCall(
                    id=block.id,
                    name=block.name,
                    arguments=dict(block.input),
                )
            )
    return CompletionResult(
        text="".join(text_parts),
        tool_calls=tool_calls,
        stop_reason=mock.stop_reason,
    )
