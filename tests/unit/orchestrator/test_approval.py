"""Tests for human-in-the-loop approval gate."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from db.models import AgentType, ApprovalRequest, Task, TaskStatus
from orchestrator.approval import (
    APPROVE_ACTION_IDS,
    ApprovalGate,
    ApprovalResult,
    build_decided_blocks,
    build_pending_blocks,
)


@pytest.fixture
def task() -> Task:
    return Task(
        id=uuid.uuid4(),
        agent_type=AgentType.IAC,
        status=TaskStatus.PENDING,
        intent="Apply Terraform changes",
        payload={"environment": "staging"},
        user_id="UREQUESTER",
        channel_id="CCHANNEL",
    )


@pytest.fixture
def approval_request(task: Task) -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid.uuid4(),
        task_id=task.id,
        requested_at=datetime.now(timezone.utc),
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.close = AsyncMock()
    return session


@pytest.fixture
def mock_redis() -> AsyncMock:
    redis_client = AsyncMock()
    redis_client.get = AsyncMock(return_value=None)
    redis_client.set = AsyncMock()
    redis_client.aclose = AsyncMock()
    return redis_client


def test_build_pending_blocks_includes_actions() -> None:
    task_id = str(uuid.uuid4())
    blocks = build_pending_blocks(
        task_id=task_id,
        summary="Scale ASG",
        details={
            "resources": ["aws_autoscaling_group.web"],
            "change_count": 1,
            "cost_delta": "+$12/mo",
            "plan_diff": "+ resource aws_instance.foo",
        },
        requester="U123",
        environment="prod",
    )
    action_blocks = [b for b in blocks if b.get("type") == "actions"]
    assert len(action_blocks) == 1
    elements = action_blocks[0]["elements"]
    assert elements[0]["action_id"] == "approve_task"
    assert elements[0]["value"] == task_id
    assert elements[1]["action_id"] == "reject_task"


def test_build_decided_blocks_removes_buttons() -> None:
    blocks = build_decided_blocks(
        task_id=str(uuid.uuid4()),
        summary="Deploy",
        details={"resources": ["vpc"]},
        requester="U1",
        environment="dev",
        approved=True,
        decided_by="UAPPROVER",
        reason="Looks good",
    )
    assert not any(b.get("type") == "actions" for b in blocks)
    assert any("Approved" in b["text"]["text"] for b in blocks if b.get("type") == "section")


@pytest.mark.asyncio
async def test_request_approval_persists_and_posts_slack(
    task: Task,
    approval_request: ApprovalRequest,
    mock_session: AsyncMock,
    mock_redis: AsyncMock,
) -> None:
    approval_repo = AsyncMock()
    approval_repo.create = AsyncMock(return_value=approval_request)
    task_repo = AsyncMock()
    task_repo.update_status = AsyncMock(return_value=task)

    slack_message = MagicMock()
    slack_message.ts = "111.222"

    gate = ApprovalGate(session=mock_session, redis_client=mock_redis)

    with (
        patch("orchestrator.approval.ApprovalRepository", return_value=approval_repo),
        patch("orchestrator.approval.TaskRepository", return_value=task_repo),
        patch(
            "tools.slack.send_approval_request",
            new_callable=AsyncMock,
            return_value=slack_message,
        ) as send_mock,
    ):
        result = await gate.request_approval(
            task,
            "Apply infra changes",
            {
                "resources": ["aws_s3_bucket.logs"],
                "change_count": 1,
                "cost_delta": "$0",
                "environment": "staging",
            },
            "CCHANNEL",
        )

    assert result.id == approval_request.id
    approval_repo.create.assert_awaited_once()
    task_repo.update_status.assert_awaited_once_with(task, TaskStatus.AWAITING_APPROVAL)
    send_mock.assert_awaited_once()
    mock_redis.set.assert_awaited()
    meta_call = mock_redis.set.await_args_list[0]
    assert meta_call.args[0].startswith("approval_meta:")


@pytest.mark.asyncio
async def test_wait_for_approval_returns_when_redis_approved(
    approval_request: ApprovalRequest,
    mock_session: AsyncMock,
    mock_redis: AsyncMock,
) -> None:
    approval_id = str(approval_request.id)
    mock_redis.get = AsyncMock(side_effect=["approved", None])

    approval_repo = AsyncMock()
    approval_repo.get_by_id = AsyncMock(
        return_value=ApprovalRequest(
            id=approval_request.id,
            task_id=approval_request.task_id,
            approved=True,
            approved_by="UAPPROVER",
            reason="Approved via Slack",
            responded_at=datetime.now(timezone.utc),
        )
    )

    gate = ApprovalGate(session=mock_session, redis_client=mock_redis)

    with patch("orchestrator.approval.ApprovalRepository", return_value=approval_repo):
        result = await gate.wait_for_approval(approval_id, timeout_seconds=5)

    assert result == ApprovalResult(
        approved=True,
        approved_by="UAPPROVER",
        reason="Approved via Slack",
    )


@pytest.mark.asyncio
async def test_wait_for_approval_expires_on_timeout(
    approval_request: ApprovalRequest,
    mock_session: AsyncMock,
    mock_redis: AsyncMock,
) -> None:
    approval_id = str(approval_request.id)
    mock_redis.get = AsyncMock(return_value=None)

    approval_repo = AsyncMock()
    approval_repo.get_by_id = AsyncMock(return_value=approval_request)
    approval_repo.mark_expired = AsyncMock(return_value=approval_request)

    task_repo = AsyncMock()
    task_repo.get_by_id = AsyncMock(
        return_value=Task(
            id=approval_request.task_id,
            agent_type=AgentType.IAC,
            status=TaskStatus.AWAITING_APPROVAL,
            intent="x",
            payload={},
            user_id="U1",
            channel_id="C1",
        )
    )

    gate = ApprovalGate(session=mock_session, redis_client=mock_redis)

    with (
        patch("orchestrator.approval.ApprovalRepository", return_value=approval_repo),
        patch("orchestrator.approval.TaskRepository", return_value=task_repo),
        patch("orchestrator.approval.asyncio.sleep", new_callable=AsyncMock),
    ):
        result = await gate.wait_for_approval(approval_id, timeout_seconds=2)

    assert result.approved is False
    assert "timed out" in result.reason.lower()
    approval_repo.mark_expired.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_slack_action_approve(
    task: Task,
    approval_request: ApprovalRequest,
    mock_session: AsyncMock,
    mock_redis: AsyncMock,
) -> None:
    approval_request.approved = None
    approval_request.responded_at = None

    approval_repo = AsyncMock()
    approval_repo.get_pending_for_task = AsyncMock(return_value=approval_request)
    approval_repo.mark_responded = AsyncMock(return_value=approval_request)

    task_repo = AsyncMock()
    task_repo.get_by_id = AsyncMock(return_value=task)
    task_repo.update_status = AsyncMock(return_value=task)

    meta = {
        "channel": "CCHANNEL",
        "ts": "111.222",
        "summary": "Deploy",
        "details": {"resources": ["vpc"]},
        "requester": "UREQUESTER",
        "environment": "staging",
    }
    mock_redis.get = AsyncMock(return_value=json.dumps(meta))

    payload = {
        "actions": [{"action_id": "approve_task", "value": str(task.id)}],
        "user": {"id": "UAPPROVER"},
        "channel": {"id": "CCHANNEL"},
        "message": {"ts": "111.222"},
    }

    gate = ApprovalGate(session=mock_session, redis_client=mock_redis)

    with (
        patch("orchestrator.approval.ApprovalRepository", return_value=approval_repo),
        patch("orchestrator.approval.TaskRepository", return_value=task_repo),
        patch("tools.slack.update_message", new_callable=AsyncMock) as update_mock,
        patch("tools.slack.send_message", new_callable=AsyncMock) as send_mock,
    ):
        await gate.handle_slack_action(payload)

    approval_repo.mark_responded.assert_awaited_once()
    kwargs = approval_repo.mark_responded.await_args.kwargs
    assert kwargs["approved"] is True
    assert kwargs["approved_by"] == "UAPPROVER"

    redis_set = [c for c in mock_redis.set.await_args_list if c.args[1] == "approved"]
    assert redis_set
    update_mock.assert_awaited_once()
    send_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_slack_action_accepts_legacy_action_ids(
    task: Task,
    approval_request: ApprovalRequest,
    mock_session: AsyncMock,
    mock_redis: AsyncMock,
) -> None:
    approval_repo = AsyncMock()
    approval_repo.get_pending_for_task = AsyncMock(return_value=approval_request)
    approval_repo.mark_responded = AsyncMock(return_value=approval_request)
    task_repo = AsyncMock()
    task_repo.get_by_id = AsyncMock(return_value=task)
    task_repo.update_status = AsyncMock(return_value=task)
    mock_redis.get = AsyncMock(return_value=None)

    gate = ApprovalGate(session=mock_session, redis_client=mock_redis)

    for action_id in APPROVE_ACTION_IDS:
        payload = {
            "actions": [{"action_id": action_id, "value": str(task.id)}],
            "user": {"id": "U1"},
            "channel": {"id": "C1"},
            "message": {"ts": "1.0"},
        }
        with (
            patch("orchestrator.approval.ApprovalRepository", return_value=approval_repo),
            patch("orchestrator.approval.TaskRepository", return_value=task_repo),
            patch("tools.slack.update_message", new_callable=AsyncMock),
            patch("tools.slack.send_message", new_callable=AsyncMock),
        ):
            await gate.handle_slack_action(payload)

    assert approval_repo.mark_responded.await_count == len(APPROVE_ACTION_IDS)
