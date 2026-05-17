"""LLM provider abstraction for DevOps Agent (Grok default, Anthropic fallback)."""

from orchestrator.llm.client import (
    AnthropicLLMClient,
    GrokLLMClient,
    LLMClient,
    MockLLMClient,
    MockSyncLLMClient,
)
from orchestrator.llm.config import (
    DEFAULT_GROK_MODEL,
    LLMConfig,
    load_llm_config,
    resolve_api_key,
    validate_llm_config,
)
from orchestrator.llm.factory import get_llm_client, get_sync_llm_client
from orchestrator.llm.loop import run_tool_loop
from orchestrator.llm.types import (
    CompletionResult,
    ToolCall,
    ToolDefinition,
    tool_from_anthropic_schema,
)

__all__ = [
    "DEFAULT_GROK_MODEL",
    "AnthropicLLMClient",
    "CompletionResult",
    "GrokLLMClient",
    "LLMClient",
    "LLMConfig",
    "MockLLMClient",
    "MockSyncLLMClient",
    "ToolCall",
    "ToolDefinition",
    "tool_from_anthropic_schema",
    "get_llm_client",
    "get_sync_llm_client",
    "load_llm_config",
    "resolve_api_key",
    "run_tool_loop",
    "validate_llm_config",
]
