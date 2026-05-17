"""Redis-backed session memory for orchestrator conversations."""

from __future__ import annotations

import json
import os
from typing import Any

import structlog
from pydantic import BaseModel
from redis.asyncio import Redis

logger = structlog.get_logger(__name__)

SESSION_KEY_PREFIX = "devops-agent:session"
MAX_MESSAGES = 20
SESSION_TTL_SECONDS = 24 * 60 * 60


class Message(BaseModel):
    role: str
    content: str


def _session_key(session_id: str) -> str:
    return f"{SESSION_KEY_PREFIX}:{session_id}:messages"


def _redis_url() -> str:
    url = os.environ.get("REDIS_URL")
    if not url:
        raise RuntimeError("REDIS_URL environment variable is required")
    return url


class SessionMemory:
    """Stores the last N messages per session with a 24-hour TTL."""

    def __init__(self, redis: Redis | None = None) -> None:
        self._redis = redis
        self._owns_client = redis is None

    async def _client(self) -> Redis:
        if self._redis is None:
            self._redis = Redis.from_url(_redis_url(), decode_responses=True)
        return self._redis

    async def close(self) -> None:
        if self._redis is not None and self._owns_client:
            await self._redis.aclose()
            self._redis = None

    async def get_context(self, session_id: str) -> list[Message]:
        client = await self._client()
        raw = await client.get(_session_key(session_id))
        if not raw:
            return []

        try:
            payload: list[dict[str, Any]] = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("session_memory_corrupt", session_id=session_id)
            return []

        messages: list[Message] = []
        for item in payload:
            try:
                messages.append(Message.model_validate(item))
            except Exception:
                logger.warning(
                    "session_message_invalid",
                    session_id=session_id,
                    item=item,
                )
        return messages

    async def add_message(self, session_id: str, role: str, content: str) -> None:
        messages = await self.get_context(session_id)
        messages.append(Message(role=role, content=content))
        if len(messages) > MAX_MESSAGES:
            messages = messages[-MAX_MESSAGES:]

        client = await self._client()
        key = _session_key(session_id)
        await client.set(
            key,
            json.dumps([m.model_dump() for m in messages]),
            ex=SESSION_TTL_SECONDS,
        )
        logger.debug(
            "session_message_added",
            session_id=session_id,
            role=role,
            message_count=len(messages),
        )

    async def clear_session(self, session_id: str) -> None:
        client = await self._client()
        await client.delete(_session_key(session_id))
        logger.info("session_cleared", session_id=session_id)
