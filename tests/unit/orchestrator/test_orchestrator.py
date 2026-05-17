"""Tests for the orchestrator."""

import pytest

from orchestrator.orchestrator import Orchestrator, TaskRequest


@pytest.fixture
def orchestrator() -> Orchestrator:
    return Orchestrator()


@pytest.mark.asyncio
async def test_dispatch_returns_pending(orchestrator: Orchestrator) -> None:
    request = TaskRequest(task_type="iac", payload={"action": "plan"})
    result = await orchestrator.dispatch(request)
    assert result.status == "pending"
