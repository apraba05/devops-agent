"""Tests for incident runbook store and executor."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.incident.runbooks import (
    RunbookExecutor,
    RunbookStore,
    _dispatch_action,
    _step_needs_approval,
    _tokenize,
)
from db.models import AgentType, Runbook, Task, TaskStatus
from orchestrator.approval import ApprovalGate, ApprovalResult


def _runbook(
    name: str,
    *,
    patterns: list[str] | None = None,
    steps: list[dict] | None = None,
) -> Runbook:
    return Runbook(
        id=uuid.uuid4(),
        name=name,
        agent_type=AgentType.INCIDENT,
        trigger_patterns=patterns or ["cpu", "high cpu"],
        steps=steps
        or [
            {
                "action": "list_running_instances",
                "params": {},
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "asg_set_desired",
                "params": {"asg_name": "web-asg", "desired": 3},
                "requires_approval": True,
                "timeout_seconds": 120,
            },
        ],
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    session = AsyncMock()
    session.commit = AsyncMock()
    session.flush = AsyncMock()
    return session


@pytest.fixture
def mock_repo() -> AsyncMock:
    repo = AsyncMock()
    repo.count_by_agent_type = AsyncMock(return_value=0)
    repo.create = AsyncMock(side_effect=lambda **kwargs: Runbook(id=uuid.uuid4(), **kwargs))
    repo.list_by_agent_type = AsyncMock(return_value=[])
    repo.get_by_name = AsyncMock(return_value=None)
    return repo


def test_tokenize_normalizes_words() -> None:
    assert "cpu" in _tokenize("High CPU utilization!")
    assert "utilization" in _tokenize("High CPU utilization!")


def test_step_needs_approval_read_only() -> None:
    assert _step_needs_approval("list_running_instances", None) is False
    assert _step_needs_approval("asg_set_desired", None) is True
    assert _step_needs_approval("aws_ssm_run", False) is False


@pytest.mark.asyncio
async def test_seed_default_runbooks_only_once(mock_session: AsyncMock, mock_repo: AsyncMock) -> None:
    store = RunbookStore(mock_session)
    with patch("agents.incident.runbooks.RunbookRepository", return_value=mock_repo):
        first = await store.seed_default_runbooks()
        mock_repo.count_by_agent_type.return_value = 7
        second = await store.seed_default_runbooks()

    assert first == 7
    assert second == 0
    assert mock_repo.create.call_count == 7


@pytest.mark.asyncio
async def test_search_ranks_by_overlap(mock_session: AsyncMock) -> None:
    rb_cpu = _runbook("high_cpu", patterns=["cpu", "high cpu", "load"])
    rb_disk = _runbook("disk_full", patterns=["disk", "storage full"])
    repo = AsyncMock()
    repo.count_by_agent_type = AsyncMock(return_value=1)
    repo.list_by_agent_type = AsyncMock(return_value=[rb_cpu, rb_disk])

    store = RunbookStore(mock_session)
    with patch("agents.incident.runbooks.RunbookRepository", return_value=repo):
        matches = await store.search(["high cpu spike", "utilization"])

    assert len(matches) >= 1
    assert matches[0].name == "high_cpu"


@pytest.mark.asyncio
async def test_get_by_name(mock_session: AsyncMock) -> None:
    rb = _runbook("memory_leak")
    repo = AsyncMock()
    repo.get_by_name = AsyncMock(return_value=rb)

    store = RunbookStore(mock_session)
    with patch("agents.incident.runbooks.RunbookRepository", return_value=repo):
        found = await store.get("memory_leak")

    assert found is rb


@pytest.mark.asyncio
async def test_dispatch_list_instances_mock() -> None:
    with patch.dict("os.environ", {"MOCK_AWS": "true"}):
        result = await _dispatch_action(
            "list_running_instances",
            {},
            timeout_seconds=60,
        )
    assert len(result) >= 1


@pytest.mark.asyncio
async def test_executor_runs_read_only_then_approval(
    mock_session: AsyncMock,
) -> None:
    runbook = _runbook("high_cpu")
    task = Task(
        id=uuid.uuid4(),
        agent_type=AgentType.INCIDENT,
        status=TaskStatus.RUNNING,
        intent="cpu incident",
        payload={},
        user_id="UOPS",
        channel_id="CINC",
    )
    approval_gate = MagicMock(spec=ApprovalGate)
    approval_gate.request_approval = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
    approval_gate.wait_for_approval = AsyncMock(
        return_value=ApprovalResult(approved=True, approved_by="UAPPROVER")
    )

    with (
        patch("agents.incident.runbooks.slack.send_message", new_callable=AsyncMock) as send_msg,
        patch("agents.incident.runbooks.slack.post_code_block", new_callable=AsyncMock),
        patch(
            "agents.incident.runbooks._dispatch_action",
            new_callable=AsyncMock,
            return_value={"ok": True},
        ) as dispatch,
    ):
        executor = RunbookExecutor(mock_session)
        result = await executor.execute(
            runbook,
            {"asg_name": "web-asg", "environment": "staging"},
            "CINC",
            approval_gate,
            task=task,
        )

    assert result.steps_completed == 2
    assert result.success is True
    assert dispatch.await_count == 2
    approval_gate.request_approval.assert_awaited_once()
    assert send_msg.await_count >= 3


@pytest.mark.asyncio
async def test_executor_skips_on_rejection(mock_session: AsyncMock) -> None:
    runbook = Runbook(
        id=uuid.uuid4(),
        name="test",
        agent_type=AgentType.INCIDENT,
        trigger_patterns=[],
        steps=[
            {
                "action": "sqs_purge",
                "params": {"queue_url": "https://sqs.us-east-1.amazonaws.com/123/q"},
                "requires_approval": True,
                "timeout_seconds": 60,
            },
        ],
    )
    task = Task(
        id=uuid.uuid4(),
        agent_type=AgentType.INCIDENT,
        status=TaskStatus.RUNNING,
        intent="test",
        payload={},
        user_id="U1",
        channel_id="C1",
    )
    approval_gate = MagicMock(spec=ApprovalGate)
    approval_gate.request_approval = AsyncMock(return_value=MagicMock(id=uuid.uuid4()))
    approval_gate.wait_for_approval = AsyncMock(
        return_value=ApprovalResult(approved=False, reason="rejected")
    )

    with (
        patch("agents.incident.runbooks.slack.send_message", new_callable=AsyncMock),
        patch("agents.incident.runbooks._dispatch_action", new_callable=AsyncMock) as dispatch,
        patch(
            "agents.incident.runbooks.TaskRepository.create",
            new_callable=AsyncMock,
            return_value=task,
        ),
    ):
        executor = RunbookExecutor(mock_session)
        result = await executor.execute(
            runbook,
            {},
            "C1",
            approval_gate,
            task=task,
        )

    assert result.steps_skipped == 1
    assert result.success is False
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_incident_agent_lookup_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    from agents.incident.agent import IncidentAgent

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    rb = _runbook("high_cpu")
    agent = IncidentAgent()
    mock_store = MagicMock()
    mock_store.search = AsyncMock(return_value=[rb])
    with patch.object(agent, "_runbook_store", MagicMock(return_value=mock_store)):
        result = await agent.lookup_runbook(["cpu high"])

    mock_store.search.assert_awaited_once_with(["cpu high"])
    assert result["matches"][0]["name"] == "high_cpu"
