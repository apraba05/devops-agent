"""Tests for specialized agents."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.incident.incident_agent import IncidentAgent
from agents.observability.observability_agent import ObservabilityAgent


@pytest.mark.asyncio
async def test_incident_agent_requires_grok_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from orchestrator.llm import load_llm_config
    from orchestrator.llm.client import GrokLLMClient
    from orchestrator.llm.factory import clear_llm_client_cache

    monkeypatch.setenv("LLM_PROVIDER", "grok")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("GROK_API_KEY", raising=False)
    clear_llm_client_cache()
    with pytest.raises(RuntimeError, match="XAI_API_KEY"):
        GrokLLMClient(load_llm_config())


@pytest.mark.asyncio
async def test_observability_agent_delegates_to_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = ObservabilityAgent()
    mock_metrics = MagicMock()
    mock_metrics.run = AsyncMock(
        return_value={"status": "completed", "agent": "observability", "message": "ok"}
    )

    with patch.object(agent, "_get_metrics_agent", return_value=mock_metrics):
        result = await agent.run({"intent_type": "observe_metrics", "intent": "check errors"})

    assert result["status"] == "completed"
    mock_metrics.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_observability_agent_stub_for_logs() -> None:
    agent = ObservabilityAgent()
    result = await agent.run({"intent_type": "observe_logs", "intent": "check errors"})
    assert result["status"] == "stub"
    assert result["agent"] == "observability"
