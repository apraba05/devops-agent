"""Tests for interfaces.api.main FastAPI application."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from db.models import AgentType, AuditLog, Task, TaskStatus
from interfaces.api.main import create_app
from orchestrator.router import AgentResult, Intent


@pytest.fixture
def api_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = "test-api-key"
    monkeypatch.setenv("API_KEY", key)
    return key


@pytest.fixture
def client(api_key: str) -> TestClient:
    return TestClient(create_app())


@pytest.fixture
def auth_headers(api_key: str) -> dict[str, str]:
    return {"X-Api-Key": api_key}


def test_api_health(client: TestClient, auth_headers: dict[str, str]) -> None:
    with patch("interfaces.api.main.get_session_factory") as mock_factory:
        mock_session = AsyncMock()
        mock_session.execute = AsyncMock()
        mock_factory.return_value.return_value.__aenter__ = AsyncMock(return_value=mock_session)
        mock_factory.return_value.return_value.__aexit__ = AsyncMock(return_value=None)

        response = client.get("/api/health", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in ("ok", "degraded")


def test_api_health_unauthorized(client: TestClient) -> None:
    response = client.get("/api/health")
    assert response.status_code == 401


def test_api_metrics(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = client.get("/api/metrics", headers=auth_headers)
    assert response.status_code == 200
    assert "devops_agent_tasks_total" in response.text
    assert "devops_agent_tool_calls_total" in response.text


def test_list_tasks(client: TestClient, auth_headers: dict[str, str]) -> None:
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    mock_task = Task(
        id=task_id,
        agent_type=AgentType.CICD,
        status=TaskStatus.COMPLETED,
        intent="cicd_status",
        payload={},
        user_id="u1",
        channel_id="s1",
        created_at=now,
        updated_at=now,
    )

    mock_session = AsyncMock()

    async def override_get_db():
        yield mock_session

    app = create_app()
    from db.session import get_db

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)

    with patch("interfaces.api.main.TaskRepository") as MockRepo:
        repo = MockRepo.return_value
        repo.list_recent = AsyncMock(return_value=[mock_task])

        response = test_client.get("/api/tasks", headers=auth_headers)

    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 1
    assert data["items"][0]["id"] == str(task_id)


def test_get_task_detail(client: TestClient, auth_headers: dict[str, str]) -> None:
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    mock_task = Task(
        id=task_id,
        agent_type=AgentType.INCIDENT,
        status=TaskStatus.COMPLETED,
        intent="incident_triage",
        payload={},
        user_id="u1",
        channel_id="s1",
        created_at=now,
        updated_at=now,
    )
    mock_audit = AuditLog(
        id=uuid.uuid4(),
        task_id=task_id,
        action="agent.incident.execute",
        actor="u1",
        timestamp=now,
        metadata_={"output": {"status": "stub"}},
    )

    mock_session = AsyncMock()

    async def override_get_db():
        yield mock_session

    app = create_app()
    from db.session import get_db

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)

    with (
        patch("interfaces.api.main.TaskRepository") as MockTaskRepo,
        patch("interfaces.api.main.AuditRepository") as MockAuditRepo,
    ):
        MockTaskRepo.return_value.get_by_id = AsyncMock(return_value=mock_task)
        MockAuditRepo.return_value.list_by_task = AsyncMock(return_value=[mock_audit])

        response = test_client.get(f"/api/tasks/{task_id}", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["task"]["id"] == str(task_id)
    assert len(body["audit_trail"]) == 1


def test_cloudwatch_webhook_accepts_notification(client: TestClient) -> None:
    alarm = {
        "AlarmName": "HighCPU",
        "NewStateValue": "ALARM",
        "StateChangeTime": "2026-05-16T12:00:00.000+0000",
    }
    sns_body = {
        "Type": "Notification",
        "MessageId": "msg-1",
        "TopicArn": "arn:aws:sns:us-east-1:123:ops",
        "Message": json.dumps(alarm),
        "Timestamp": "2026-05-16T12:00:00.000Z",
        "SignatureVersion": "1",
        "Signature": "sig",
        "SigningCertURL": "https://sns.us-east-1.amazonaws.com/cert.pem",
    }

    with (
        patch("interfaces.api.main.verify_sns_signature", return_value=True),
        patch("interfaces.api.main._process_cloudwatch_alarm", new_callable=AsyncMock),
    ):
        response = client.post(
            "/webhooks/cloudwatch",
            content=json.dumps(sns_body),
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_github_webhook_workflow_run(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "gh-secret")
    payload = {"action": "completed", "workflow_run": {"id": 99, "name": "CI"}}

    with patch("interfaces.api.main.verify_github_signature", return_value=True):
        with patch(
            "interfaces.api.main.DeploymentTracker.on_workflow_webhook",
            new_callable=AsyncMock,
        ) as mock_handler:
            response = client.post(
                "/webhooks/github",
                content=json.dumps(payload),
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "workflow_run",
                    "X-Hub-Signature-256": "sha256=abc",
                },
            )

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_pagerduty_webhook(client: TestClient) -> None:
    payload = {
        "event": "incident.trigger",
        "incident": {"id": "PINC1", "title": "API down", "status": "triggered"},
    }

    with patch(
        "interfaces.api.main._process_pagerduty_event",
        new_callable=AsyncMock,
    ) as mock_process:
        response = client.post("/webhooks/pagerduty", json=payload)

    assert response.status_code == 200
    assert response.json()["status"] == "accepted"


def test_api_chat(client: TestClient, auth_headers: dict[str, str]) -> None:
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    mock_task = Task(
        id=task_id,
        agent_type=AgentType.OBSERVABILITY,
        status=TaskStatus.COMPLETED,
        intent="observe_logs",
        payload={"message": "show logs"},
        user_id="user-1",
        channel_id="session-1",
        created_at=now,
        updated_at=now,
    )
    intent = Intent(
        type="observe_logs",
        agent=AgentType.OBSERVABILITY,
        confidence=0.9,
        extracted_params={"log_group": "/aws/lambda/api"},
        requires_approval=False,
    )
    agent_result = AgentResult(
        task_id=task_id,
        intent_type="observe_logs",
        agent_type=AgentType.OBSERVABILITY,
        output={"status": "ok"},
        requires_approval=False,
    )

    mock_session = AsyncMock()

    async def override_get_db():
        yield mock_session

    app = create_app()
    from db.session import get_db

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)

    mock_memory = MagicMock()
    mock_memory.get_context = AsyncMock(return_value=[])
    mock_memory.add_message = AsyncMock()
    mock_memory.close = AsyncMock()

    mock_router = MagicMock()
    mock_router.parse_intent = MagicMock(return_value=intent)
    mock_router.route = AsyncMock(return_value=agent_result)

    with (
        patch("interfaces.api.main.SessionMemory", return_value=mock_memory),
        patch("interfaces.api.main.IntentRouter", return_value=mock_router),
        patch("interfaces.api.main.TaskRepository") as MockRepo,
    ):
        MockRepo.return_value.create = AsyncMock(return_value=mock_task)

        response = test_client.post(
            "/api/chat",
            headers=auth_headers,
            json={
                "message": "show me api logs",
                "session_id": "session-1",
                "user_id": "user-1",
            },
        )

    assert response.status_code == 200
    body = response.json()
    assert body["task_id"] == str(task_id)
    assert body["requires_approval"] is False


def test_api_chat_requires_approval(client: TestClient, auth_headers: dict[str, str]) -> None:
    task_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    mock_task = Task(
        id=task_id,
        agent_type=AgentType.IAC,
        status=TaskStatus.AWAITING_APPROVAL,
        intent="iac_provision",
        payload={},
        user_id="user-1",
        channel_id="session-1",
        created_at=now,
        updated_at=now,
    )
    intent = Intent(
        type="iac_provision",
        agent=AgentType.IAC,
        confidence=0.95,
        extracted_params={"environment": "prod"},
        requires_approval=True,
    )

    mock_session = AsyncMock()

    async def override_get_db():
        yield mock_session

    app = create_app()
    from db.session import get_db

    app.dependency_overrides[get_db] = override_get_db
    test_client = TestClient(app)

    mock_memory = MagicMock()
    mock_memory.get_context = AsyncMock(return_value=[])
    mock_memory.add_message = AsyncMock()
    mock_memory.close = AsyncMock()

    mock_router = MagicMock()
    mock_router.parse_intent = MagicMock(return_value=intent)

    with (
        patch("interfaces.api.main.SessionMemory", return_value=mock_memory),
        patch("interfaces.api.main.IntentRouter", return_value=mock_router),
        patch("interfaces.api.main.TaskRepository") as MockRepo,
    ):
        MockRepo.return_value.create = AsyncMock(return_value=mock_task)

        response = test_client.post(
            "/api/chat",
            headers=auth_headers,
            json={
                "message": "provision prod vpc",
                "session_id": "session-1",
                "user_id": "user-1",
            },
        )

    assert response.status_code == 200
    assert response.json()["requires_approval"] is True
    mock_router.route.assert_not_called()
