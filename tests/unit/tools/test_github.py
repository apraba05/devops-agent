"""Tests for GitHub tools (mocked PyGithub via _run_sync)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

import tools.github as github


def _sample_run() -> github.WorkflowRun:
    now = datetime.now(timezone.utc)
    return github.WorkflowRun(
        id=42,
        name="CI",
        status="completed",
        conclusion="success",
        created_at=now,
        duration_seconds=120.0,
        url="https://github.com/org/repo/actions/runs/42",
        workflow_id=1,
    )


@pytest.mark.asyncio
async def test_list_workflows() -> None:
    summaries = [
        github.WorkflowSummary(
            id=1,
            name="CI",
            status="active",
            created_at=datetime.now(timezone.utc),
            url="https://github.com/org/repo/actions/workflows/ci.yml",
        )
    ]
    with patch.object(github, "_run_sync", new_callable=AsyncMock, return_value=summaries):
        result = await github.list_workflows("org/repo")

    assert len(result) == 1
    assert result[0].name == "CI"


@pytest.mark.asyncio
async def test_list_workflow_runs() -> None:
    runs = [_sample_run()]
    with patch.object(github, "_run_sync", new_callable=AsyncMock, return_value=runs):
        result = await github.list_workflow_runs("org/repo", 1, status="completed")

    assert result[0].id == 42
    assert result[0].conclusion == "success"


@pytest.mark.asyncio
async def test_get_run_logs() -> None:
    with patch.object(
        github, "_run_sync", new_callable=AsyncMock, return_value="log line 1\n"
    ):
        logs = await github.get_run_logs("org/repo", 42)

    assert "log line" in logs


@pytest.mark.asyncio
async def test_trigger_workflow() -> None:
    run = _sample_run()
    with patch.object(github, "_run_sync", new_callable=AsyncMock, return_value=run):
        result = await github.trigger_workflow(
            "org/repo", 1, "main", inputs={"env": "staging"}
        )

    assert result.status == "completed"


@pytest.mark.asyncio
async def test_cancel_run() -> None:
    with patch.object(github, "_run_sync", new_callable=AsyncMock, return_value=True):
        ok = await github.cancel_run("org/repo", 42)

    assert ok is True


@pytest.mark.asyncio
async def test_get_run_status() -> None:
    status = github.RunStatus(
        **_sample_run().model_dump(),
        run_number=7,
        event="push",
    )
    with patch.object(github, "_run_sync", new_callable=AsyncMock, return_value=status):
        result = await github.get_run_status("org/repo", 42)

    assert result.run_number == 7
    assert result.event == "push"


@pytest.mark.asyncio
async def test_find_workflow_by_name() -> None:
    summaries = [
        github.WorkflowSummary(
            id=1,
            name="CI",
            status="active",
            created_at=datetime.now(timezone.utc),
            url="https://github.com/org/repo/actions/workflows/ci.yml",
        ),
        github.WorkflowSummary(
            id=2,
            name="Deploy Production",
            status="active",
            created_at=datetime.now(timezone.utc),
            url="https://github.com/org/repo/actions/workflows/deploy.yml",
        ),
    ]
    with patch.object(github, "list_workflows", new_callable=AsyncMock, return_value=summaries):
        exact = await github.find_workflow_by_name("org/repo", "CI")
        partial = await github.find_workflow_by_name("org/repo", "deploy")

    assert exact is not None
    assert exact.name == "CI"
    assert partial is not None
    assert "Deploy" in partial.name
