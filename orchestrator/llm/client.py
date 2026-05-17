"""LLM client implementations: Grok (OpenAI-compatible), Anthropic, and mock."""

from __future__ import annotations

import asyncio
import json
import time
from abc import ABC, abstractmethod
from typing import Any, Literal

import structlog
from anthropic import AsyncAnthropic, Anthropic
from openai import APIConnectionError, APIStatusError, AsyncOpenAI, OpenAI, RateLimitError

from observability.otel import log_llm_usage
from orchestrator.llm.config import LLMConfig
from orchestrator.llm.types import CompletionResult, ToolCall, ToolDefinition

logger = structlog.get_logger(__name__)

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 529})


class LLMClient(ABC):
    """Async LLM client with tool-use support."""

    provider: str
    model: str

    @abstractmethod
    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "unknown",
    ) -> CompletionResult:
        """Run one completion turn (may include tool calls in the response)."""


class SyncLLMClient(ABC):
    """Synchronous LLM client for intent routing."""

    provider: str
    model: str

    @abstractmethod
    def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "router",
    ) -> CompletionResult:
        ...


def _should_retry(exc: Exception) -> bool:
    if isinstance(exc, RateLimitError):
        return True
    if isinstance(exc, APIConnectionError):
        return True
    if isinstance(exc, APIStatusError) and exc.status_code in _RETRYABLE_STATUS:
        return True
    # Anthropic errors
    status = getattr(exc, "status_code", None)
    if status in _RETRYABLE_STATUS:
        return True
    return False


async def _retry_async(
    fn: Any,
    *,
    max_retries: int,
    agent: str,
    provider: str,
) -> Any:
    delay = 1.0
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return await fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= max_retries or not _should_retry(exc):
                raise
            logger.warning(
                "llm_retry",
                agent=agent,
                provider=provider,
                attempt=attempt + 1,
                error=str(exc),
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
    raise last_exc  # pragma: no cover


def _retry_sync(
    fn: Any,
    *,
    max_retries: int,
    agent: str,
    provider: str,
) -> Any:
    delay = 1.0
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= max_retries or not _should_retry(exc):
                raise
            logger.warning(
                "llm_retry",
                agent=agent,
                provider=provider,
                attempt=attempt + 1,
                error=str(exc),
            )
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
    raise last_exc  # pragma: no cover


def _openai_tools(tools: list[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        }
        for t in tools
    ]


def _anthropic_tools(tools: list[ToolDefinition]) -> list[dict[str, Any]]:
    return [
        {
            "name": t.name,
            "description": t.description,
            "input_schema": t.parameters,
        }
        for t in tools
    ]


def _parse_openai_tool_calls(message: Any) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for tc in message.tool_calls or []:
        fn = tc.function
        try:
            args = json.loads(fn.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        if not isinstance(args, dict):
            args = {}
        calls.append(
            ToolCall(id=tc.id, name=fn.name, arguments=args),
        )
    return calls


class GrokLLMClient(LLMClient):
    """xAI Grok via OpenAI-compatible chat completions API."""

    provider = "grok"

    def __init__(self, config: LLMConfig) -> None:
        if not config.api_key:
            raise RuntimeError(
                "XAI_API_KEY or GROK_API_KEY is required when LLM_PROVIDER=grok"
            )
        self.model = config.model
        self._config = config
        self._client = AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout_seconds,
            max_retries=0,
        )

    def _build_messages(
        self, messages: list[dict[str, Any]], system: str | None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        out.extend(messages)
        return out

    def _tool_choice(
        self, tool_choice: str | dict[str, Any] | None
    ) -> str | dict[str, Any] | None:
        if tool_choice is None:
            return None
        if isinstance(tool_choice, str):
            return tool_choice
        if tool_choice.get("type") == "tool":
            name = tool_choice.get("name")
            if name:
                return {"type": "function", "function": {"name": name}}
        return tool_choice

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "unknown",
    ) -> CompletionResult:
        openai_messages = self._build_messages(messages, system)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": openai_messages,
            "max_tokens": max_tokens or self._config.max_tokens_default,
        }
        if tools:
            kwargs["tools"] = _openai_tools(tools)
            mapped = self._tool_choice(tool_choice)
            if mapped is not None:
                kwargs["tool_choice"] = mapped

        async def _call() -> CompletionResult:
            response = await self._client.chat.completions.create(**kwargs)
            choice = response.choices[0]
            msg = choice.message
            usage = response.usage
            input_tokens = int(usage.prompt_tokens) if usage else 0
            output_tokens = int(usage.completion_tokens) if usage else 0
            log_llm_usage(
                agent,
                input_tokens,
                output_tokens,
                provider=self.provider,
                model=self.model,
            )
            tool_calls = _parse_openai_tool_calls(msg)
            stop = "tool_use" if tool_calls else "end_turn"
            return CompletionResult(
                text=msg.content or "",
                tool_calls=tool_calls,
                stop_reason=stop,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

        return await _retry_async(
            _call,
            max_retries=self._config.max_retries,
            agent=agent,
            provider=self.provider,
        )


class GrokSyncLLMClient(SyncLLMClient):
    provider = "grok"

    def __init__(self, config: LLMConfig) -> None:
        if not config.api_key:
            raise RuntimeError(
                "XAI_API_KEY or GROK_API_KEY is required when LLM_PROVIDER=grok"
            )
        self.model = config.model
        self._config = config
        self._client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout_seconds,
            max_retries=0,
        )
        self._async = GrokLLMClient(config)

    def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "router",
    ) -> CompletionResult:
        openai_messages = self._async._build_messages(messages, system)
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": openai_messages,
            "max_tokens": max_tokens or self._config.max_tokens_default,
        }
        if tools:
            kwargs["tools"] = _openai_tools(tools)
            mapped = self._async._tool_choice(tool_choice)
            if mapped is not None:
                kwargs["tool_choice"] = mapped

        def _call() -> CompletionResult:
            response = self._client.chat.completions.create(**kwargs)
            choice = response.choices[0]
            msg = choice.message
            usage = response.usage
            input_tokens = int(usage.prompt_tokens) if usage else 0
            output_tokens = int(usage.completion_tokens) if usage else 0
            log_llm_usage(
                agent,
                input_tokens,
                output_tokens,
                provider=self.provider,
                model=self.model,
            )
            tool_calls = _parse_openai_tool_calls(msg)
            stop = "tool_use" if tool_calls else "end_turn"
            return CompletionResult(
                text=msg.content or "",
                tool_calls=tool_calls,
                stop_reason=stop,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

        return _retry_sync(
            _call,
            max_retries=self._config.max_retries,
            agent=agent,
            provider=self.provider,
        )


class AnthropicLLMClient(LLMClient):
    provider = "anthropic"

    def __init__(self, config: LLMConfig) -> None:
        if not config.api_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic"
            )
        self.model = config.model
        self._config = config
        self._client = AsyncAnthropic(api_key=config.api_key)

    def _tool_choice(
        self, tool_choice: str | dict[str, Any] | None
    ) -> dict[str, Any] | Literal["auto", "any"] | None:
        if tool_choice is None:
            return None
        if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
            name = tool_choice.get("function", {}).get("name")
            if name:
                return {"type": "tool", "name": name}
        return tool_choice  # type: ignore[return-value]

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "unknown",
    ) -> CompletionResult:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens or self._config.max_tokens_default,
            "messages": messages,
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = _anthropic_tools(tools)
            tc = self._tool_choice(tool_choice)
            if tc is not None:
                kwargs["tool_choice"] = tc

        async def _call() -> CompletionResult:
            response = await self._client.messages.create(**kwargs)
            log_llm_usage(
                agent,
                response.usage.input_tokens,
                response.usage.output_tokens,
                provider=self.provider,
                model=self.model,
            )
            text_parts: list[str] = []
            tool_calls: list[ToolCall] = []
            for block in response.content:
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
                stop_reason=response.stop_reason or "end_turn",
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )

        return await _retry_async(
            _call,
            max_retries=self._config.max_retries,
            agent=agent,
            provider=self.provider,
        )


class AnthropicSyncLLMClient(SyncLLMClient):
    provider = "anthropic"

    def __init__(self, config: LLMConfig) -> None:
        if not config.api_key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is required when LLM_PROVIDER=anthropic"
            )
        self.model = config.model
        self._config = config
        self._client = Anthropic(api_key=config.api_key)
        self._async_helper = AnthropicLLMClient(config)

    def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "router",
    ) -> CompletionResult:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens or self._config.max_tokens_default,
            "messages": messages,
        }
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = _anthropic_tools(tools)
            tc = self._async_helper._tool_choice(tool_choice)
            if tc is not None:
                kwargs["tool_choice"] = tc

        def _call() -> CompletionResult:
            response = self._client.messages.create(**kwargs)
            log_llm_usage(
                agent,
                response.usage.input_tokens,
                response.usage.output_tokens,
                provider=self.provider,
                model=self.model,
            )
            text_parts: list[str] = []
            tool_calls: list[ToolCall] = []
            for block in response.content:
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
                stop_reason=response.stop_reason or "end_turn",
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )

        return _retry_sync(
            _call,
            max_retries=self._config.max_retries,
            agent=agent,
            provider=self.provider,
        )


class MockLLMClient(LLMClient):
    """Deterministic mock for tests and local demo without API keys."""

    provider = "mock"

    def __init__(self, config: LLMConfig) -> None:
        self.model = config.model or "mock"
        self._responses: list[CompletionResult] = []
        self.calls: list[dict[str, Any]] = []

    def queue_response(self, result: CompletionResult) -> None:
        self._responses.append(result)

    async def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "unknown",
    ) -> CompletionResult:
        self.calls.append(
            {
                "messages": messages,
                "system": system,
                "tools": tools,
                "tool_choice": tool_choice,
                "agent": agent,
            }
        )
        if self._responses:
            return self._responses.pop(0)
        return CompletionResult(text="Mock LLM response", stop_reason="end_turn")


class MockSyncLLMClient(SyncLLMClient):
    provider = "mock"

    def __init__(self, config: LLMConfig) -> None:
        self.model = config.model or "mock"
        self._responses: list[CompletionResult] = []
        self.calls: list[dict[str, Any]] = []

    def queue_response(self, result: CompletionResult) -> None:
        self._responses.append(result)

    def complete(
        self,
        *,
        messages: list[dict[str, Any]],
        system: str | None = None,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        max_tokens: int | None = None,
        agent: str = "router",
    ) -> CompletionResult:
        self.calls.append(
            {
                "messages": messages,
                "system": system,
                "tools": tools,
                "tool_choice": tool_choice,
                "agent": agent,
            }
        )
        if self._responses:
            return self._responses.pop(0)
        return CompletionResult(text="Mock LLM response", stop_reason="end_turn")
