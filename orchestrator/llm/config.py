"""Environment-driven LLM configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

# Latency-optimized Grok with tool/function calling (xAI docs, May 2026).
DEFAULT_GROK_MODEL = "grok-4.20-0309-non-reasoning"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-20250514"
XAI_BASE_URL = "https://api.x.ai/v1"


@dataclass(frozen=True)
class LLMConfig:
    provider: str
    model: str
    api_key: str
    base_url: str
    max_retries: int
    timeout_seconds: float
    max_tokens_default: int


def resolve_api_key(provider: str) -> str:
    """Return API key for the given provider from environment."""
    if provider == "grok":
        return (
            os.environ.get("XAI_API_KEY", "").strip()
            or os.environ.get("GROK_API_KEY", "").strip()
        )
    if provider == "anthropic":
        return os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if provider == "mock":
        return "mock-key"
    raise ValueError(f"Unknown LLM provider: {provider}")


def load_llm_config() -> LLMConfig:
    provider = os.environ.get("LLM_PROVIDER", "grok").strip().lower() or "grok"
    if provider not in {"grok", "anthropic", "mock"}:
        raise ValueError(
            f"Invalid LLM_PROVIDER={provider!r}; expected grok, anthropic, or mock"
        )

    if provider == "grok":
        model = os.environ.get("GROK_MODEL", DEFAULT_GROK_MODEL).strip() or DEFAULT_GROK_MODEL
        base_url = os.environ.get("XAI_BASE_URL", XAI_BASE_URL).strip() or XAI_BASE_URL
    elif provider == "anthropic":
        model = (
            os.environ.get("ANTHROPIC_MODEL", DEFAULT_ANTHROPIC_MODEL).strip()
            or DEFAULT_ANTHROPIC_MODEL
        )
        base_url = ""
    else:
        model = os.environ.get("GROK_MODEL", DEFAULT_GROK_MODEL).strip() or DEFAULT_GROK_MODEL
        base_url = ""

    return LLMConfig(
        provider=provider,
        model=model,
        api_key=resolve_api_key(provider),
        base_url=base_url,
        max_retries=int(os.environ.get("LLM_MAX_RETRIES", "3")),
        timeout_seconds=float(os.environ.get("LLM_TIMEOUT_SECONDS", "120")),
        max_tokens_default=int(os.environ.get("LLM_MAX_TOKENS", "8192")),
    )


def validate_llm_config(config: LLMConfig | None = None) -> None:
    """Validate LLM credentials; raise in production when the API key is missing."""
    cfg = config or load_llm_config()
    if cfg.provider == "mock":
        return
    if cfg.api_key and not cfg.api_key.startswith("xai-..."):
        logger.info(
            "llm_config_ok",
            provider=cfg.provider,
            model=cfg.model,
        )
        return

    hint = (
        "Run: devops-agent configure\n"
        "Set XAI_API_KEY (https://console.x.ai) or LLM_PROVIDER=mock for offline demo."
    )
    env = os.environ.get("ENVIRONMENT", "development").lower()
    if env == "production":
        raise RuntimeError(f"Missing LLM API key for provider={cfg.provider}. {hint}")

    logger.warning("llm_api_key_missing", provider=cfg.provider, hint=hint)
