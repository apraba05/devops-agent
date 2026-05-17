"""Tests for the CI/CD agent (mocked Claude + GitHub)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agents.cicd.agent import (
    CICDAgent,
    DeploymentNotApprovedError,
    DeploymentTracker,
    _analyze_logs_heuristic,
)
from tests.llm_helpers import legacy_mock_to_completion
from tools.github import RunStatus, WorkflowRun, WorkflowSummary


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_id: str, inputs: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inputs)


def _mock_response(*, stop_reason: str, content: list) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=content)


def _sample_run(*, status: str = "completed", conclusion: str = "success") -> WorkflowRun:
    now = datetime.now(timezone.utc)
    return WorkflowRun(
        id=99,
        name="Deploy staging",
        status=status,
        conclusion=conclusion,
        created_at=now,
        duration_seconds=60.0,
        url="https://github.com/org/repo/actions/runs/99",
        workflow_id=10,
        head_branch="staging",
        head_sha="abc123",
    )


@pytest.fixture
def agent() -> CICDAgent:
    return CICDAgent()


@pytest.mark.asyncio
async def test_get_build_logs_truncated(agent: CICDAgent) -> None:
    long_logs = "x" * 6000
    with patch(
        "agents.cicd.agent.github.get_run_logs",
        new_callable=AsyncMock,
        return_value=long_logs,
    ):
        result = await agent.get_build_logs("org/repo", 42)

    assert result["truncated"] is True
    assert len(result["logs"]) == 5000
    assert result["total_chars"] == 6000


@pytest.mark.asyncio
async def test_analyze_build_failure_heuristics(agent: CICDAgent) -> None:
    logs = "##[group]Run tests\n##[error]pytest failed: AssertionError\n"
    with patch(
        "agents.cicd.agent.github.get_run_logs",
        new_callable=AsyncMock,
        return_value=logs,
    ):
        analysis = await agent.analyze_build_failure("org/repo", 7)

    assert analysis.run_id == 7
    assert analysis.failing_step == "Run tests"
    assert any("pytest" in line.lower() for line in analysis.error_lines)
    assert "test" in analysis.suggested_fix.lower()


def test_analyze_logs_heuristic_unit() -> None:
    logs = "##[group]Install\nnpm ERR! code 1\n##[error]Process completed with exit code 1."
    analysis = _analyze_logs_heuristic(logs, 1, "org/repo")
    assert "npm" in analysis.suggested_fix.lower() or "Dependency" in analysis.suggested_fix


@pytest.mark.asyncio
async def test_trigger_deployment_prod_requires_approval(agent: CICDAgent) -> None:
    agent._approval_granted = False
    workflow = WorkflowSummary(
        id=10,
        name="Deploy",
        status="active",
        created_at=datetime.now(timezone.utc),
        url="https://github.com/org/repo/actions/workflows/deploy.yml",
    )

    with patch(
        "agents.cicd.agent.github.find_workflow_by_name",
        new_callable=AsyncMock,
        return_value=workflow,
    ):
        with pytest.raises(DeploymentNotApprovedError):
            await agent.trigger_deployment("org/repo", "Deploy", "main", "prod")

    denied = await agent._dispatch_tool(
        "trigger_deployment",
        {
            "repo": "org/repo",
            "workflow_id": "Deploy",
            "ref": "main",
            "environment": "prod",
        },
    )
    assert denied.get("requires_approval") is True


@pytest.mark.asyncio
async def test_trigger_deployment_staging(agent: CICDAgent) -> None:
    run = _sample_run()
    workflow = WorkflowSummary(
        id=10,
        name="Deploy",
        status="active",
        created_at=datetime.now(timezone.utc),
        url="https://github.com/org/repo/actions/workflows/deploy.yml",
    )

    with (
        patch(
            "agents.cicd.agent.github.find_workflow_by_name",
            new_callable=AsyncMock,
            return_value=workflow,
        ),
        patch(
            "agents.cicd.agent.github.trigger_workflow",
            new_callable=AsyncMock,
            return_value=run,
        ),
    ):
        result = await agent.trigger_deployment("org/repo", "Deploy", "main", "staging")

    assert result["run_id"] == 99
    assert result["environment"] == "staging"


@pytest.mark.asyncio
async def test_rollback_requires_approval(agent: CICDAgent) -> None:
    agent._approval_granted = False
    denied = await agent._dispatch_tool(
        "rollback_deployment",
        {"repo": "org/repo", "environment": "prod", "target_sha": "deadbeef"},
    )
    assert denied.get("requires_approval") is True


@pytest.mark.asyncio
async def test_get_pipeline_status(agent: CICDAgent) -> None:
    runs = [
        _sample_run(status="in_progress", conclusion=None),
        _sample_run(),
    ]
    workflow = WorkflowSummary(
        id=10,
        name="CI",
        status="active",
        created_at=datetime.now(timezone.utc),
        url="https://github.com/org/repo/actions/workflows/ci.yml",
    )

    with (
        patch(
            "agents.cicd.agent.github.find_workflow_by_name",
            new_callable=AsyncMock,
            return_value=workflow,
        ),
        patch(
            "agents.cicd.agent.github.list_workflow_runs",
            new_callable=AsyncMock,
            return_value=runs,
        ),
    ):
        status = await agent.get_pipeline_status("org/repo", "CI")

    assert status.workflow_name == "CI"
    assert status.current_run is not None
    assert status.current_run.status == "in_progress"
    assert len(status.recent_runs) == 2


@pytest.mark.asyncio
async def test_get_deployment_metrics(agent: CICDAgent) -> None:
    now = datetime.now(timezone.utc)
    workflows = [
        WorkflowSummary(
            id=1,
            name="Deploy Production",
            status="active",
            created_at=now,
            url="https://example.com/deploy",
            path=".github/workflows/deploy.yml",
        )
    ]
    runs = [
        _sample_run(conclusion="success"),
        _sample_run(conclusion="failure"),
    ]

    with (
        patch(
            "agents.cicd.agent.github.list_workflows",
            new_callable=AsyncMock,
            return_value=workflows,
        ),
        patch(
            "agents.cicd.agent.github.list_workflow_runs",
            new_callable=AsyncMock,
            return_value=runs,
        ),
    ):
        metrics = await agent.get_deployment_metrics("org/repo", days=7)

    assert metrics.total_deployments == 2
    assert metrics.failed_deployments == 1
    assert metrics.successful_deployments == 1
    assert metrics.change_failure_rate == 0.5


@pytest.mark.asyncio
async def test_run_awaiting_approval_on_prod(agent: CICDAgent) -> None:
    workflow = WorkflowSummary(
        id=10,
        name="Deploy",
        status="active",
        created_at=datetime.now(timezone.utc),
        url="https://github.com/org/repo/actions/workflows/deploy.yml",
    )
    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[
                _tool_block(
                    "trigger_deployment",
                    "t1",
                    {
                        "repo": "org/repo",
                        "workflow_id": "Deploy",
                        "ref": "main",
                        "environment": "prod",
                    },
                ),
            ],
        ),
        _mock_response(stop_reason="end_turn", content=[_text_block("Needs approval.")]),
    ]

    with (
        patch.object(
            agent._client,
            "complete",
            AsyncMock(side_effect=[legacy_mock_to_completion(r) for r in responses]),
        ),
        patch(
            "agents.cicd.agent.github.find_workflow_by_name",
            new_callable=AsyncMock,
            return_value=workflow,
        ),
    ):
        result = await agent.run(
            {
                "intent_type": "cicd_trigger",
                "intent": "Deploy main to prod",
                "extracted_params": {
                    "repo": "org/repo",
                    "environment": "prod",
                    "ref": "main",
                },
            }
        )

    assert result["status"] == "awaiting_approval"
    assert result["requires_approval"] is True
    assert result["deployment"] is not None


@pytest.mark.asyncio
async def test_deployment_tracker_watch_posts_slack() -> None:
    tracker = DeploymentTracker(poll_interval_seconds=0)
    statuses = [
        RunStatus(
            **_sample_run(status="in_progress", conclusion=None).model_dump(),
            run_number=1,
            event="workflow_dispatch",
        ),
        RunStatus(
            **_sample_run(status="completed", conclusion="success").model_dump(),
            run_number=1,
            event="workflow_dispatch",
        ),
    ]

    with (
        patch(
            "agents.cicd.agent.github.get_run_status",
            new_callable=AsyncMock,
            side_effect=statuses,
        ),
        patch(
            "agents.cicd.agent.slack.send_message",
            new_callable=AsyncMock,
            return_value="1.0",
        ) as mock_slack,
    ):
        await tracker._poll_until_done("org/repo", 99, "C123")

    assert mock_slack.await_count >= 2


@pytest.mark.asyncio
async def test_deployment_tracker_webhook_starts_watch() -> None:
    tracker = DeploymentTracker(poll_interval_seconds=0)
    payload = {
        "action": "in_progress",
        "workflow_run": {"id": 55},
        "repository": {"full_name": "org/repo"},
    }

    with (
        patch.object(tracker, "watch_deployment", new_callable=AsyncMock) as mock_watch,
        patch.dict("os.environ", {"DEVOPS_AGENT_DEPLOY_SLACK_CHANNEL": "C999"}),
    ):
        await tracker.on_workflow_webhook(payload)

    mock_watch.assert_awaited_once_with("org/repo", 55, "C999")
