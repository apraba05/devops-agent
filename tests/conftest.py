"""Shared pytest fixtures for DevOps Agent."""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
import respx
from fakeredis import aioredis as fakeredis_aioredis
from httpx import Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from db.models import Base


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Baseline environment for isolated tests."""
    monkeypatch.setenv("MOCK_AWS", "true")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("XAI_API_KEY", "test-xai-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test-token")
    monkeypatch.setenv("PROMETHEUS_PORT", "0")


@pytest.fixture
def mock_aws_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")


@pytest_asyncio.fixture
async def async_engine():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
        await session.rollback()


@pytest.fixture
def fakeredis_client():
    return fakeredis_aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def mock_redis(fakeredis_client) -> Any:
    return fakeredis_client


@pytest.fixture
def mock_llm_client(mocker: pytest.MockFixture) -> MagicMock:
    """Shared async LLM client mock for agent tests."""
    from orchestrator.llm.factory import clear_llm_client_cache

    clear_llm_client_cache()
    client = MagicMock()
    mocker.patch("orchestrator.llm.get_llm_client", return_value=client)
    return client


@pytest.fixture
def mock_sync_llm_client(mocker: pytest.MockFixture) -> MagicMock:
    """Shared sync LLM client mock for IntentRouter tests."""
    from orchestrator.llm.factory import clear_llm_client_cache

    clear_llm_client_cache()
    client = MagicMock()
    mocker.patch("orchestrator.llm.get_sync_llm_client", return_value=client)
    return client


@pytest.fixture
def httpx_mock() -> respx.MockRouter:
    with respx.mock(assert_all_called=False) as router:
        yield router


@pytest.fixture
def slack_api_mock(httpx_mock: respx.MockRouter) -> respx.MockRouter:
    httpx_mock.post("https://slack.com/api/chat.postMessage").mock(
        return_value=Response(
            200,
            json={"ok": True, "ts": "1234567890.123456", "channel": "C123"},
        )
    )
    httpx_mock.post("https://slack.com/api/chat.update").mock(
        return_value=Response(200, json={"ok": True, "ts": "1234567890.123456"})
    )
    httpx_mock.post("https://slack.com/api/conversations.create").mock(
        return_value=Response(
            200,
            json={"ok": True, "channel": {"id": "C999", "name": "opsagent-alerts"}},
        )
    )
    return httpx_mock


@pytest.fixture
def sample_log_event() -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "timestamp": now,
        "message": '{"level":"ERROR","msg":"connection timeout"}',
        "log_stream": "stream-1",
    }
