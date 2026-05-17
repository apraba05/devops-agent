"""Intent classification and agent routing for DevOps Agent."""

from __future__ import annotations

import json
import uuid
from enum import Enum
from typing import Any

import structlog
from pydantic import BaseModel, Field

from orchestrator.llm import get_sync_llm_client
from orchestrator.llm.client import SyncLLMClient
from orchestrator.llm.types import tool_from_anthropic_schema
from sqlalchemy.ext.asyncio import AsyncSession

from agents.cicd.cicd_agent import CICDAgent
from agents.iac.iac_agent import IaCAgent
from agents.incident.incident_agent import IncidentAgent
from agents.observability.observability_agent import ObservabilityAgent
from db.models import AgentType, AuditLog, Task
from db.repository import AuditRepository

logger = structlog.get_logger(__name__)

SYSTEM_PROMPT = (
    "You are DevOps Agent's intent parser. Classify the user's DevOps request into exactly "
    "one intent type. Extract structured parameters from the message (AWS region, resource "
    "names, environment, time ranges, etc.). Flag any action that modifies infrastructure "
    "or triggers deployments as requiring_approval=True. Return a JSON object."
)

READ_ONLY_INTENTS = frozenset(
    {
        "iac_drift",
        "cicd_status",
        "observe_logs",
        "observe_metrics",
        "observe_cost",
        "incident_triage",
        "incident_postmortem",
    }
)

INTENT_TYPES = frozenset(
    {
        "iac_provision",
        "iac_drift",
        "cicd_trigger",
        "cicd_status",
        "cicd_rollback",
        "observe_logs",
        "observe_metrics",
        "observe_cost",
        "incident_triage",
        "incident_runbook",
        "incident_postmortem",
    }
)

INTENT_TO_AGENT_TYPE: dict[str, AgentType] = {
    "iac_provision": AgentType.IAC,
    "iac_drift": AgentType.IAC,
    "cicd_trigger": AgentType.CICD,
    "cicd_status": AgentType.CICD,
    "cicd_rollback": AgentType.CICD,
    "observe_logs": AgentType.OBSERVABILITY,
    "observe_metrics": AgentType.OBSERVABILITY,
    "observe_cost": AgentType.OBSERVABILITY,
    "incident_triage": AgentType.INCIDENT,
    "incident_runbook": AgentType.INCIDENT,
    "incident_postmortem": AgentType.INCIDENT,
}

AGENT_RUNNERS: dict[AgentType, type] = {
    AgentType.IAC: IaCAgent,
    AgentType.CICD: CICDAgent,
    AgentType.OBSERVABILITY: ObservabilityAgent,
    AgentType.INCIDENT: IncidentAgent,
}


class IntentType(str, Enum):
    IAC_PROVISION = "iac_provision"
    IAC_DRIFT = "iac_drift"
    CICD_TRIGGER = "cicd_trigger"
    CICD_STATUS = "cicd_status"
    CICD_ROLLBACK = "cicd_rollback"
    OBSERVE_LOGS = "observe_logs"
    OBSERVE_METRICS = "observe_metrics"
    OBSERVE_COST = "observe_cost"
    INCIDENT_TRIAGE = "incident_triage"
    INCIDENT_RUNBOOK = "incident_runbook"
    INCIDENT_POSTMORTEM = "incident_postmortem"


class Intent(BaseModel):
    type: str
    agent: AgentType
    confidence: float = Field(ge=0.0, le=1.0)
    extracted_params: dict[str, Any] = Field(default_factory=dict)
    requires_approval: bool = False


class AgentResult(BaseModel):
    task_id: uuid.UUID
    intent_type: str
    agent_type: AgentType
    output: dict[str, Any]
    audit_log_id: uuid.UUID | None = None
    requires_approval: bool = False


CLASSIFY_INTENT_TOOL: dict[str, Any] = {
    "name": "classify_intent",
    "description": (
        "Classify a DevOps user request into a single intent with structured parameters."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "intent_type": {
                "type": "string",
                "enum": sorted(INTENT_TYPES),
                "description": "The classified intent type.",
            },
            "agent": {
                "type": "string",
                "enum": [a.value for a in AgentType],
                "description": "Target agent for this intent.",
            },
            "confidence": {
                "type": "number",
                "description": "Classification confidence from 0.0 to 1.0.",
            },
            "extracted_params": {
                "type": "object",
                "description": (
                    "Structured parameters such as region, environment, resource names, "
                    "and time ranges."
                ),
                "additionalProperties": True,
            },
            "requires_approval": {
                "type": "boolean",
                "description": (
                    "True when the action modifies infrastructure, triggers deployments, "
                    "or performs automated remediation."
                ),
            },
        },
        "required": [
            "intent_type",
            "agent",
            "confidence",
            "extracted_params",
            "requires_approval",
        ],
    },
}


def _build_user_content(user_message: str, context: dict[str, Any]) -> str:
    if not context:
        return user_message
    return (
        f"User message:\n{user_message}\n\n"
        f"Additional context:\n{json.dumps(context, default=str)}"
    )


def _parse_tool_input(raw: dict[str, Any]) -> Intent:
    intent_type = raw["intent_type"]
    if intent_type not in INTENT_TYPES:
        raise ValueError(f"Unknown intent type: {intent_type}")

    agent_value = raw["agent"]
    try:
        agent_type = AgentType(agent_value)
    except ValueError as exc:
        raise ValueError(f"Unknown agent: {agent_value}") from exc

    expected_agent = INTENT_TO_AGENT_TYPE[intent_type]
    if agent_type != expected_agent:
        logger.warning(
            "intent_agent_mismatch",
            intent_type=intent_type,
            classified_agent=agent_type.value,
            expected_agent=expected_agent.value,
        )
        agent_type = expected_agent

    intent = Intent(
        type=intent_type,
        agent=agent_type,
        confidence=float(raw["confidence"]),
        extracted_params=dict(raw.get("extracted_params") or {}),
        requires_approval=bool(raw.get("requires_approval", False)),
    )
    intent.requires_approval = IntentRouter.requires_approval(intent)
    return intent


class IntentRouter:
    """Classifies DevOps intents and routes tasks to specialized agents."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        client: SyncLLMClient | None = None,
    ) -> None:
        self._session = session
        self._client = client
        self._audit_repo = AuditRepository(session)

    @property
    def client(self) -> SyncLLMClient:
        if self._client is None:
            self._client = get_sync_llm_client()
        return self._client

    def parse_intent(self, user_message: str, context: dict[str, Any]) -> Intent:
        """Classify a user message into a structured Intent via LLM tool use."""
        logger.info("parse_intent_start", message_length=len(user_message))
        classify_tool = tool_from_anthropic_schema(CLASSIFY_INTENT_TOOL)
        response = self.client.complete(
            max_tokens=1024,
            system=SYSTEM_PROMPT,
            tools=[classify_tool],
            tool_choice={"type": "tool", "name": "classify_intent"},
            messages=[
                {
                    "role": "user",
                    "content": _build_user_content(user_message, context),
                }
            ],
            agent="router",
        )

        tool_input: dict[str, Any] | None = None
        for tc in response.tool_calls:
            if tc.name == "classify_intent":
                tool_input = tc.arguments
                break

        if tool_input is None:
            raise RuntimeError("LLM did not return classify_intent tool output")

        intent = _parse_tool_input(tool_input)
        logger.info(
            "parse_intent_complete",
            intent_type=intent.type,
            agent=intent.agent.value,
            confidence=intent.confidence,
            requires_approval=intent.requires_approval,
        )
        return intent

    @staticmethod
    def requires_approval(intent: Intent) -> bool:
        """Return True when the intent requires human approval before execution."""
        params = intent.extracted_params
        action = str(params.get("action", "")).lower()

        if intent.type == "iac_provision":
            return True

        if intent.type.startswith("iac_") and action in {"apply", "destroy"}:
            return True

        if intent.type == "cicd_trigger":
            environment = str(params.get("environment", "")).lower()
            return environment in {"prod", "production"}

        if intent.type == "cicd_rollback":
            return True

        if intent.type == "incident_runbook":
            return bool(params.get("auto_remediate") or params.get("auto_remediation"))

        if intent.type in READ_ONLY_INTENTS:
            return False

        return False

    async def route(self, intent: Intent, task: Task) -> AgentResult:
        """Dispatch the task to the mapped agent and record an audit log entry."""
        agent_cls = AGENT_RUNNERS[intent.agent]
        agent = agent_cls()

        task_payload = {
            "intent_type": intent.type,
            "intent": task.intent,
            "payload": task.payload,
            "extracted_params": intent.extracted_params,
            "user_id": task.user_id,
            "channel_id": task.channel_id,
        }

        logger.info(
            "route_task",
            task_id=str(task.id),
            intent_type=intent.type,
            agent=intent.agent.value,
        )

        output = await agent.run(task_payload)

        audit_entry: AuditLog = await self._audit_repo.create(
            action=f"agent.{intent.agent.value}.execute",
            actor=task.user_id,
            task_id=task.id,
            metadata={
                "intent_type": intent.type,
                "confidence": intent.confidence,
                "extracted_params": intent.extracted_params,
                "requires_approval": intent.requires_approval,
                "output": output,
            },
        )

        return AgentResult(
            task_id=task.id,
            intent_type=intent.type,
            agent_type=intent.agent,
            output=output,
            audit_log_id=audit_entry.id,
            requires_approval=intent.requires_approval,
        )
