"""Tests for the IaC agent (mocked Claude + Terraform)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.iac.agent import AgentResult, ApplyNotApprovedError, IaCAgent, PlanSummary
from tests.llm_helpers import legacy_mock_to_completion
from tools.terraform import PlanResult, ResourceChange, ValidationResult


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_id: str, inputs: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inputs)


def _mock_response(*, stop_reason: str, content: list) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=content)


@pytest.fixture
def agent() -> IaCAgent:
    return IaCAgent()


@pytest.mark.asyncio
async def test_generate_terraform_writes_templates(agent: IaCAgent, tmp_path) -> None:
    agent._working_dir = str(tmp_path)
    result = await agent.generate_terraform(
        "s3",
        {
            "environment": "staging",
            "project": "devops-agent",
            "region": "us-west-2",
            "bucket_name": "opsagent-staging-data",
        },
    )

    assert "main.tf" in result["files_written"][0]
    main_tf = (tmp_path / "main.tf").read_text(encoding="utf-8")
    assert "aws_s3_bucket" in main_tf
    assert "ManagedBy" in main_tf
    assert (tmp_path / "variables.tf").exists()
    assert (tmp_path / "outputs.tf").exists()


@pytest.mark.asyncio
async def test_apply_terraform_requires_approval(agent: IaCAgent, tmp_path) -> None:
    agent._working_dir = str(tmp_path)
    agent._approval_granted = False

    with pytest.raises(ApplyNotApprovedError):
        await agent.apply_terraform()

    denied = await agent._dispatch_tool("apply_terraform", {})
    assert "error" in denied


@pytest.mark.asyncio
async def test_apply_terraform_with_approval(agent: IaCAgent, tmp_path) -> None:
    agent._working_dir = str(tmp_path)
    agent._approval_granted = True

    async def _fake_stream(*_a, **_k):
        yield "Apply complete"

    apply_result = SimpleNamespace(
        model_dump=lambda: {"success": True, "resources_changed": []},
    )

    with (
        patch("agents.iac.agent.terraform.apply_stream", side_effect=_fake_stream),
        patch(
            "agents.iac.agent.terraform.apply",
            new_callable=AsyncMock,
            return_value=apply_result,
        ),
    ):
        payload = await agent.apply_terraform()

    assert payload["success"] is True
    assert payload["streamed_lines"] == 1


@pytest.mark.asyncio
async def test_estimate_cost_mock_without_api_key(
    agent: IaCAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("INFRACOST_API_KEY", raising=False)
    estimate = await agent.estimate_cost("{}")
    assert estimate["mock"] is True
    assert estimate["monthly_cost_delta"] > 0


@pytest.mark.asyncio
async def test_list_aws_resources_ec2_mock(agent: IaCAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")
    result = await agent.list_aws_resources("ec2", "us-east-1")
    assert result["resource_type"] == "ec2"
    assert len(result["resources"]) >= 1


@pytest.mark.asyncio
async def test_run_plan_phase_awaiting_approval(agent: IaCAgent, tmp_path) -> None:
    plan = PlanResult(
        success=True,
        stdout="{}",
        stderr="",
        duration_seconds=0.1,
        add=[
            ResourceChange(
                address="aws_s3_bucket.main",
                resource_type="aws_s3_bucket",
                name="main",
                actions=["create"],
            )
        ],
    )
    validate = ValidationResult(
        success=True,
        stdout="",
        stderr="",
        duration_seconds=0.1,
        valid=True,
    )

    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[
                _tool_block("generate_terraform", "t1", {"resource_type": "s3", "config": {}}),
            ],
        ),
        _mock_response(
            stop_reason="tool_use",
            content=[
                _tool_block("run_terraform_validate", "t2", {}),
                _tool_block("run_terraform_plan", "t3", {}),
            ],
        ),
        _mock_response(stop_reason="end_turn", content=[_text_block("Plan ready for review.")]),
    ]
    mock_complete = AsyncMock(
        side_effect=[legacy_mock_to_completion(r) for r in responses],
    )

    with (
        patch.object(agent._client, "complete", mock_complete),
        patch(
            "agents.iac.agent.terraform.init",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(success=True),
        ),
        patch(
            "agents.iac.agent.terraform.plan",
            new_callable=AsyncMock,
            return_value=plan,
        ),
        patch(
            "agents.iac.agent.terraform.validate",
            new_callable=AsyncMock,
            return_value=validate,
        ),
    ):
        result = await agent.run(
            {
                "intent": "Create staging S3 bucket",
                "params": {"working_dir": str(tmp_path)},
            }
        )

    assert result["status"] == "awaiting_approval"
    assert result["plan_summary"] is not None
    assert result["plan_summary"]["adds"] == 1
    assert result["plan_summary"]["valid"] is True


@pytest.mark.asyncio
async def test_run_apply_phase_posts_slack(agent: IaCAgent, tmp_path) -> None:
    agent._last_plan_summary = PlanSummary(adds=1, valid=True)

    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[_tool_block("apply_terraform", "t1", {})],
        ),
        _mock_response(stop_reason="end_turn", content=[_text_block("Apply done.")]),
    ]

    async def _fake_stream(*_a, **_k):
        yield "line"

    apply_result = MagicMock()
    apply_result.model_dump.return_value = {"success": True}

    with (
        patch.object(
            agent._client,
            "complete",
            AsyncMock(side_effect=[legacy_mock_to_completion(r) for r in responses]),
        ),
        patch("agents.iac.agent.terraform.apply_stream", side_effect=_fake_stream),
        patch(
            "agents.iac.agent.terraform.apply",
            new_callable=AsyncMock,
            return_value=apply_result,
        ),
        patch(
            "agents.iac.agent.slack.send_message",
            new_callable=AsyncMock,
            return_value="123.456",
        ) as mock_slack,
    ):
        result = await agent.run(
            {
                "intent": "Apply approved plan",
                "params": {
                    "working_dir": str(tmp_path),
                    "approval_granted": True,
                    "slack_channel": "C123",
                    "task_id": "task-1",
                },
            }
        )

    assert result["status"] == "completed"
    assert mock_slack.await_count >= 1


@pytest.mark.asyncio
async def test_plan_summary_from_plan(agent: IaCAgent) -> None:
    plan = PlanResult(
        success=True,
        stdout=json.dumps({"resource_changes": []}),
        stderr="",
        duration_seconds=1.0,
        add=[
            ResourceChange(
                address="aws_vpc.main",
                resource_type="aws_vpc",
                name="main",
                actions=["create"],
            )
        ],
        change=[],
        destroy=[],
        estimated_cost=10.5,
    )
    agent._update_plan_summary(plan)
    assert agent._last_plan_summary is not None
    assert agent._last_plan_summary.adds == 1
    assert agent._last_plan_summary.estimated_monthly_cost_delta == 10.5
