"""Tests for IntentRouter classification and routing."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from db.models import AgentType, Task, TaskStatus
from orchestrator.llm.types import CompletionResult, ToolCall
from orchestrator.router import AgentResult, Intent, IntentRouter


def _mock_llm_response(payload: dict) -> CompletionResult:
    return CompletionResult(
        tool_calls=[
            ToolCall(id="toolu_test", name="classify_intent", arguments=payload),
        ],
        stop_reason="tool_use",
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def router(mock_session: AsyncMock) -> IntentRouter:
    client = MagicMock()
    return IntentRouter(mock_session, client=client)


INTENT_CLASSIFICATION_CASES = [
    (
        "Show Lambda error metrics for the last hour",
        {
            "intent_type": "observe_metrics",
            "agent": "observability",
            "confidence": 0.97,
            "extracted_params": {"namespace": "AWS/Lambda", "metric_name": "Errors"},
            "requires_approval": True,
        },
        "observe_metrics",
        AgentType.OBSERVABILITY,
        False,
    ),
    (
        "Tail application logs for 5xx errors",
        {
            "intent_type": "observe_logs",
            "agent": "observability",
            "confidence": 0.95,
            "extracted_params": {"log_group": "/devops_agent/app"},
            "requires_approval": False,
        },
        "observe_logs",
        AgentType.OBSERVABILITY,
        False,
    ),
    (
        "What is our AWS spend forecast?",
        {
            "intent_type": "observe_cost",
            "agent": "observability",
            "confidence": 0.91,
            "extracted_params": {"days": 30},
            "requires_approval": False,
        },
        "observe_cost",
        AgentType.OBSERVABILITY,
        False,
    ),
    (
        "Provision a staging S3 bucket in us-west-2",
        {
            "intent_type": "iac_provision",
            "agent": "iac",
            "confidence": 0.93,
            "extracted_params": {"environment": "staging", "region": "us-west-2"},
            "requires_approval": True,
        },
        "iac_provision",
        AgentType.IAC,
        True,
    ),
    (
        "Apply terraform changes to production",
        {
            "intent_type": "iac_drift",
            "agent": "iac",
            "confidence": 0.88,
            "extracted_params": {"action": "apply", "environment": "prod"},
            "requires_approval": True,
        },
        "iac_drift",
        AgentType.IAC,
        True,
    ),
    (
        "Deploy main branch to production",
        {
            "intent_type": "cicd_trigger",
            "agent": "cicd",
            "confidence": 0.92,
            "extracted_params": {"environment": "prod", "workflow": "deploy"},
            "requires_approval": True,
        },
        "cicd_trigger",
        AgentType.CICD,
        True,
    ),
    (
        "Trigger staging deploy workflow",
        {
            "intent_type": "cicd_trigger",
            "agent": "cicd",
            "confidence": 0.9,
            "extracted_params": {"environment": "staging"},
            "requires_approval": True,
        },
        "cicd_trigger",
        AgentType.CICD,
        False,
    ),
    (
        "What's the status of the deploy pipeline?",
        {
            "intent_type": "cicd_status",
            "agent": "cicd",
            "confidence": 0.89,
            "extracted_params": {"repo": "org/api"},
            "requires_approval": False,
        },
        "cicd_status",
        AgentType.CICD,
        False,
    ),
    (
        "Triage the PagerDuty incident for API errors",
        {
            "intent_type": "incident_triage",
            "agent": "incident",
            "confidence": 0.86,
            "extracted_params": {"service": "api"},
            "requires_approval": False,
        },
        "incident_triage",
        AgentType.INCIDENT,
        False,
    ),
    (
        "Run restart-service runbook with auto remediation",
        {
            "intent_type": "incident_runbook",
            "agent": "incident",
            "confidence": 0.85,
            "extracted_params": {"runbook": "restart-service", "auto_remediate": True},
            "requires_approval": True,
        },
        "incident_runbook",
        AgentType.INCIDENT,
        True,
    ),
]


@pytest.mark.parametrize(
    ("message", "payload", "expected_type", "expected_agent", "expected_approval"),
    INTENT_CLASSIFICATION_CASES,
    ids=[case[2] for case in INTENT_CLASSIFICATION_CASES],
)
def test_parse_intent_classifications(
    router: IntentRouter,
    message: str,
    payload: dict,
    expected_type: str,
    expected_agent: AgentType,
    expected_approval: bool,
) -> None:
    router.client.complete.return_value = _mock_llm_response(payload)
    intent = router.parse_intent(message, {"session_id": "sess-test"})
    assert intent.type == expected_type
    assert intent.agent == expected_agent
    assert intent.requires_approval is expected_approval


def test_requires_approval_read_only(router: IntentRouter) -> None:
    intent = Intent(
        type="observe_logs",
        agent=AgentType.OBSERVABILITY,
        confidence=0.95,
        extracted_params={"log_group": "/aws/lambda/api"},
        requires_approval=True,
    )
    assert router.requires_approval(intent) is False


def test_requires_approval_iac_provision(router: IntentRouter) -> None:
    intent = Intent(
        type="iac_provision",
        agent=AgentType.IAC,
        confidence=0.9,
        extracted_params={"region": "us-east-1"},
    )
    assert router.requires_approval(intent) is True


def test_parse_intent_corrects_agent_mismatch(router: IntentRouter) -> None:
    router.client.complete.return_value = _mock_llm_response(
        {
            "intent_type": "cicd_status",
            "agent": "iac",
            "confidence": 0.8,
            "extracted_params": {},
            "requires_approval": False,
        }
    )
    intent = router.parse_intent("What's the deploy status?", {})
    assert intent.type == "cicd_status"
    assert intent.agent == AgentType.CICD


@pytest.mark.asyncio
async def test_route_dispatches_agent_and_audits(
    router: IntentRouter,
    mock_session: AsyncMock,
) -> None:
    task_id = uuid.uuid4()
    audit_id = uuid.uuid4()

    task = Task(
        id=task_id,
        agent_type=AgentType.OBSERVABILITY,
        status=TaskStatus.PENDING,
        intent="observe_logs",
        payload={"log_group": "/devops_agent/app"},
        user_id="user-1",
        channel_id="C123",
    )

    intent = Intent(
        type="observe_logs",
        agent=AgentType.OBSERVABILITY,
        confidence=0.99,
        extracted_params={"log_group": "/devops_agent/app"},
    )

    audit_entry = MagicMock()
    audit_entry.id = audit_id
    router._audit_repo.create = AsyncMock(return_value=audit_entry)

    result = await router.route(intent, task)

    assert isinstance(result, AgentResult)
    assert result.task_id == task_id
    assert result.intent_type == "observe_logs"
    assert result.agent_type == AgentType.OBSERVABILITY
    assert result.output["status"] == "stub"
    assert result.audit_log_id == audit_id
