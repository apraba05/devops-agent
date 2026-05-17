"""Unit tests for LLM provider abstraction."""

from __future__ import annotations

import os

import pytest

from orchestrator.llm import (
    CompletionResult,
    MockLLMClient,
    MockSyncLLMClient,
    ToolCall,
    ToolDefinition,
    get_llm_client,
    get_sync_llm_client,
    load_llm_config,
    resolve_api_key,
    tool_from_anthropic_schema,
)
from orchestrator.llm.config import LLMConfig
from orchestrator.llm.factory import clear_llm_client_cache


@pytest.fixture(autouse=True)
def _clear_llm_cache() -> None:
    clear_llm_client_cache()
    yield
    clear_llm_client_cache()


def test_load_llm_config_defaults_grok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    cfg = load_llm_config()
    assert cfg.provider == "grok"
    assert "grok" in cfg.model


def test_resolve_api_key_grok_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.setenv("GROK_API_KEY", "from-grok-env")
    assert resolve_api_key("grok") == "from-grok-env"


def test_tool_from_anthropic_schema() -> None:
    tool = tool_from_anthropic_schema(
        {
            "name": "classify_intent",
            "description": "Classify intent",
            "input_schema": {"type": "object", "properties": {}},
        }
    )
    assert tool.name == "classify_intent"
    assert tool.parameters["type"] == "object"


@pytest.mark.asyncio
async def test_mock_llm_client_queues_responses() -> None:
    cfg = LLMConfig(
        provider="mock",
        model="mock",
        api_key="mock",
        base_url="",
        max_retries=0,
        timeout_seconds=30.0,
        max_tokens_default=1024,
    )
    client = MockLLMClient(cfg)
    client.queue_response(
        CompletionResult(
            tool_calls=[
                ToolCall(id="t1", name="ping", arguments={}),
            ],
            stop_reason="tool_use",
        )
    )
    client.queue_response(CompletionResult(text="done", stop_reason="end_turn"))

    first = await client.complete(messages=[{"role": "user", "content": "hi"}])
    assert first.has_tool_calls
    second = await client.complete(messages=[{"role": "user", "content": "hi"}])
    assert second.text == "done"


def test_get_llm_client_mock_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    client = get_llm_client()
    assert client.provider == "mock"


def test_get_sync_llm_client_mock_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    client = get_sync_llm_client()
    assert client.provider == "mock"


def test_grok_client_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "grok")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    from orchestrator.llm.client import GrokLLMClient

    cfg = load_llm_config()
    with pytest.raises(RuntimeError, match="XAI_API_KEY"):
        GrokLLMClient(cfg)


def test_sync_mock_for_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    client = get_sync_llm_client()
    assert isinstance(client, MockSyncLLMClient)
    client.queue_response(
        CompletionResult(
            tool_calls=[
                ToolCall(
                    id="tc1",
                    name="classify_intent",
                    arguments={"intent_type": "observe_logs"},
                )
            ]
        )
    )
    result = client.complete(
        messages=[{"role": "user", "content": "show logs"}],
        tools=[
            ToolDefinition(
                name="classify_intent",
                description="x",
                parameters={"type": "object"},
            )
        ],
    )
    assert result.tool_calls[0].name == "classify_intent"
