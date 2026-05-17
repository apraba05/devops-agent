"""Observability agent for metrics, logs, and alerting."""

from __future__ import annotations

from typing import Any

import structlog

from agents.observability.metrics import MetricsAgent

logger = structlog.get_logger(__name__)


class ObservabilityAgent:
    """Routes observability intents to specialized sub-agents."""

    def __init__(self) -> None:
        self._metrics_agent: MetricsAgent | None = None

    def _get_metrics_agent(self) -> MetricsAgent:
        if self._metrics_agent is None:
            self._metrics_agent = MetricsAgent()
        return self._metrics_agent

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
        intent_type = (
            task.get("intent_type")
            or task.get("intent")
            or (task.get("payload") or {}).get("intent_type")
            or ""
        )
        logger.info("observability_agent_run", intent_type=intent_type)

        if intent_type == "observe_metrics":
            return await self._get_metrics_agent().run(task)

        # TODO: observe_logs, observe_cost sub-agents
        return {"status": "stub", "agent": "observability", "intent_type": intent_type}
