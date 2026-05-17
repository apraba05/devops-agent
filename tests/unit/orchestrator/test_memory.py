"""Tests for Redis session memory."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from orchestrator.memory import MAX_MESSAGES, SESSION_TTL_SECONDS, Message, SessionMemory


@pytest.fixture
def redis_client() -> AsyncMock:
    client = AsyncMock()
    client.get = AsyncMock(return_value=None)
    client.set = AsyncMock()
    client.delete = AsyncMock()
    return client


@pytest.fixture
def memory(redis_client: AsyncMock) -> SessionMemory:
    return SessionMemory(redis=redis_client)


@pytest.mark.asyncio
async def test_get_context_empty(memory: SessionMemory, redis_client: AsyncMock) -> None:
    messages = await memory.get_context("sess-empty")
    assert messages == []
    redis_client.get.assert_awaited_once_with("devops-agent:session:sess-empty:messages")


@pytest.mark.asyncio
async def test_add_message_stores_and_trims(
    memory: SessionMemory,
    redis_client: AsyncMock,
) -> None:
    existing = [
        Message(role="user", content=f"msg-{i}").model_dump()
        for i in range(MAX_MESSAGES)
    ]
    redis_client.get.return_value = json.dumps(existing)

    await memory.add_message("sess-1", "assistant", "latest reply")

    redis_client.set.assert_awaited_once()
    key, payload, *_ = redis_client.set.await_args.args
    kwargs = redis_client.set.await_args.kwargs

    assert key == "devops-agent:session:sess-1:messages"
    assert kwargs["ex"] == SESSION_TTL_SECONDS

    stored = json.loads(payload)
    assert len(stored) == MAX_MESSAGES
    assert stored[-1]["role"] == "assistant"
    assert stored[-1]["content"] == "latest reply"
    assert stored[0]["content"] == "msg-1"


@pytest.mark.asyncio
async def test_get_context_returns_messages(
    memory: SessionMemory,
    redis_client: AsyncMock,
) -> None:
    redis_client.get.return_value = json.dumps(
        [
            {"role": "user", "content": "deploy api"},
            {"role": "assistant", "content": "routing to cicd"},
        ]
    )

    messages = await memory.get_context("sess-2")

    assert len(messages) == 2
    assert messages[0] == Message(role="user", content="deploy api")
    assert messages[1] == Message(role="assistant", content="routing to cicd")


@pytest.mark.asyncio
async def test_clear_session(memory: SessionMemory, redis_client: AsyncMock) -> None:
    await memory.clear_session("sess-3")
    redis_client.delete.assert_awaited_once_with("devops-agent:session:sess-3:messages")
