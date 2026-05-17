"""Factory for LLM clients based on environment configuration."""

from __future__ import annotations

from functools import lru_cache

from orchestrator.llm.client import (
    AnthropicLLMClient,
    AnthropicSyncLLMClient,
    GrokLLMClient,
    GrokSyncLLMClient,
    LLMClient,
    MockLLMClient,
    MockSyncLLMClient,
    SyncLLMClient,
)
from orchestrator.llm.config import LLMConfig, load_llm_config


@lru_cache(maxsize=1)
def _cached_config() -> LLMConfig:
    return load_llm_config()


def get_llm_client(*, config: LLMConfig | None = None) -> LLMClient:
    cfg = config or _cached_config()
    if cfg.provider == "grok":
        return GrokLLMClient(cfg)
    if cfg.provider == "anthropic":
        return AnthropicLLMClient(cfg)
    return MockLLMClient(cfg)


def get_sync_llm_client(*, config: LLMConfig | None = None) -> SyncLLMClient:
    cfg = config or _cached_config()
    if cfg.provider == "grok":
        return GrokSyncLLMClient(cfg)
    if cfg.provider == "anthropic":
        return AnthropicSyncLLMClient(cfg)
    return MockSyncLLMClient(cfg)


def clear_llm_client_cache() -> None:
    """Clear cached config (useful in tests)."""
    _cached_config.cache_clear()
