"""Shared agentic tool-use loop for DevOps Agent specialists."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import structlog

from orchestrator.llm.client import LLMClient
from orchestrator.llm.types import ToolDefinition, tool_from_anthropic_schema

logger = structlog.get_logger(__name__)

ToolHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
ShouldStop = Callable[[int, str, list[dict[str, Any]]], bool]


def _normalize_tools(tools: list[dict[str, Any]] | list[ToolDefinition]) -> list[ToolDefinition]:
    out: list[ToolDefinition] = []
    for t in tools:
        if isinstance(t, ToolDefinition):
            out.append(t)
        else:
            out.append(tool_from_anthropic_schema(t))
    return out


def _openai_tool_result_message(tool_call_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": tool_call_id,
        "content": json.dumps(payload, default=str),
    }


def _anthropic_tool_result_message(tool_call_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": tool_call_id,
                "content": json.dumps(payload, default=str),
            }
        ],
    }


async def run_tool_loop(
    client: LLMClient,
    *,
    system: str,
    user_message: str,
    tools: list[dict[str, Any]] | list[ToolDefinition],
    dispatch: ToolHandler,
    max_iterations: int = 15,
    agent: str = "unknown",
    allow_apply: bool = False,
    should_stop: ShouldStop | None = None,
    tool_gate: Callable[[str], bool] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """
    Run a multi-turn tool loop until the model ends or should_stop returns True.

    tool_gate: if provided, return False to skip executing a tool (result is error dict).
    """
    tool_defs = _normalize_tools(tools)
    messages: list[dict[str, Any]] = [{"role": "user", "content": user_message}]
    tool_trace: list[dict[str, Any]] = []
    final_text = ""
    use_openai_format = client.provider in {"grok", "mock"}

    for iteration in range(max_iterations):
        logger.info("agent_tool_loop_iteration", agent=agent, iteration=iteration + 1)
        result = await client.complete(
            messages=messages,
            system=system,
            tools=tool_defs,
            agent=agent,
        )
        final_text = result.text or final_text

        if not result.has_tool_calls:
            break

        if use_openai_format:
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": result.text or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments),
                        },
                    }
                    for tc in result.tool_calls
                ],
            }
            messages.append(assistant_msg)
        else:
            assistant_content: list[dict[str, Any]] = []
            if result.text:
                assistant_content.append({"type": "text", "text": result.text})
            for tc in result.tool_calls:
                assistant_content.append(
                    {
                        "type": "tool_use",
                        "id": tc.id,
                        "name": tc.name,
                        "input": tc.arguments,
                    }
                )
            messages.append({"role": "assistant", "content": assistant_content})

        tool_result_messages: list[dict[str, Any]] = []

        for tc in result.tool_calls:
            if tool_gate and not tool_gate(tc.name):
                payload = {
                    "error": f"Tool {tc.name} not allowed in current phase.",
                }
            elif tc.name == "apply_terraform" and not allow_apply:
                payload = {
                    "error": "Apply not allowed in plan phase. Return plan summary for approval.",
                }
            else:
                payload = await dispatch(tc.name, tc.arguments)

            tool_trace.append(
                {"tool": tc.name, "input": tc.arguments, "result": payload},
            )
            if use_openai_format:
                tool_result_messages.append(
                    _openai_tool_result_message(tc.id, payload),
                )
            else:
                tool_result_messages.append(
                    _anthropic_tool_result_message(tc.id, payload),
                )

        if use_openai_format:
            messages.extend(tool_result_messages)
        else:
            messages.append(
                {
                    "role": "user",
                    "content": [m["content"][0] for m in tool_result_messages],
                }
            )

        if should_stop and should_stop(iteration, final_text, tool_trace):
            break

    return final_text, tool_trace
