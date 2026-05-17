"""Tests for IaC drift detection and cost analysis."""

from __future__ import annotations

import json
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.iac.drift import (
    CostAnalyzer,
    DriftDetector,
    DriftSeverity,
    classify_attribute_severity,
    classify_resource_severity,
)
from tools import aws

DRIFT_PLAN_JSON = "\n".join(
    [
        json.dumps(
            {
                "resource_changes": [
                    {
                        "address": "aws_security_group.web",
                        "type": "aws_security_group",
                        "name": "web",
                        "change": {
                            "actions": ["update"],
                            "before": {"ingress": [{"from_port": 443}]},
                            "after": {"ingress": [{"from_port": 80}]},
                        },
                    },
                    {
                        "address": "aws_instance.app",
                        "type": "aws_instance",
                        "name": "app",
                        "change": {
                            "actions": ["update"],
                            "before": {"tags": {"Name": "app"}},
                            "after": {"tags": {"Name": "app-v2"}},
                        },
                    },
                ]
            }
        )
    ]
)

INFRACOST_RESPONSE = {
    "projects": [
        {
            "summary": {"totalMonthlyCost": "100.00", "currency": "USD"},
            "pastBreakdown": {"summary": {"totalMonthlyCost": "80.00"}},
            "diff": {
                "summary": {"totalMonthlyCost": "120.00"},
                "resources": [
                    {
                        "name": "aws_instance.app",
                        "resourceType": "aws_instance",
                        "monthlyCost": "15.00",
                        "monthlyCostDiff": "5.00",
                    }
                ],
            },
        }
    ]
}


def test_classify_security_group_critical() -> None:
    severity = classify_resource_severity("aws_security_group", [])
    assert severity == DriftSeverity.CRITICAL


def test_classify_tags_warning() -> None:
    from agents.iac.drift import AttributeDrift

    attrs = [
        AttributeDrift(
            attribute="tags",
            expected={"a": "1"},
            actual={"a": "2"},
            severity=classify_attribute_severity("aws_instance", "tags"),
        )
    ]
    assert classify_resource_severity("aws_instance", attrs) == DriftSeverity.WARNING


@pytest.mark.asyncio
async def test_detect_parses_drift_and_severity() -> None:
    detector = DriftDetector()
    mock_result = MagicMock()
    mock_result.has_drift = True
    mock_result.stdout = DRIFT_PLAN_JSON
    mock_result.duration_seconds = 1.5

    with (
        patch(
            "agents.iac.drift.terraform.detect_drift_refresh_only",
            new_callable=AsyncMock,
            return_value=mock_result,
        ),
        patch(
            "agents.iac.drift.slack.send_message",
            new_callable=AsyncMock,
        ) as mock_slack,
    ):
        report = await detector.detect("/tmp/infra", "#ops-alerts")

    assert report.has_drift
    assert report.severity_counts.get("critical", 0) >= 1
    assert any(r.address == "aws_security_group.web" for r in report.drifted_resources)
    assert report.recommended_action
    mock_slack.assert_awaited()


@pytest.mark.asyncio
async def test_detect_critical_pages_and_slacks() -> None:
    detector = DriftDetector()
    mock_result = MagicMock()
    mock_result.has_drift = True
    mock_result.stdout = DRIFT_PLAN_JSON
    mock_result.duration_seconds = 0.5

    with (
        patch(
            "agents.iac.drift.terraform.detect_drift_refresh_only",
            new_callable=AsyncMock,
            return_value=mock_result,
        ),
        patch(
            "agents.iac.drift.pagerduty.create_incident",
            new_callable=AsyncMock,
            return_value="dedup-key",
        ) as mock_pd,
        patch(
            "agents.iac.drift.slack.send_message",
            new_callable=AsyncMock,
        ) as mock_slack,
        patch.dict(
            "os.environ",
            {"PAGERDUTY_ROUTING_KEY": "test-routing-key"},
        ),
    ):
        report = await detector.detect("/tmp/infra", "#ops-alerts")

    assert report.severity_counts.get("critical", 0) >= 1
    mock_pd.assert_awaited()
    assert mock_slack.await_count >= 1


@pytest.mark.asyncio
async def test_analyze_plan_cost_infracost() -> None:
    analyzer = CostAnalyzer()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()
    mock_response.json = MagicMock(return_value=INFRACOST_RESPONSE)

    with (
        patch.dict("os.environ", {"INFRACOST_API_KEY": "test-key"}),
        patch("httpx.AsyncClient") as mock_client_cls,
    ):
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        mock_client.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = mock_client

        delta = await analyzer.analyze_plan_cost({"format_version": "1.0"})

    assert delta.monthly_cost_delta != 0 or delta.monthly_cost_after >= 0
    blocks = delta.format_slack_blocks()
    assert blocks[0]["type"] == "header"


@pytest.mark.asyncio
async def test_analyze_account_cost_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")
    analyzer = CostAnalyzer()

    with patch.object(
        CostAnalyzer,
        "_week_over_week_change",
        new_callable=AsyncMock,
        return_value=(25.5, True),
    ):
        report = await analyzer.analyze_account_cost(days=30)

    assert report.total > 0
    assert len(report.top_cost_drivers) == 5
    assert report.week_over_week_alert is True
    markdown = report.to_slack_markdown()
    assert "AWS cost report" in markdown
    assert "Week-over-week" in markdown


@pytest.mark.asyncio
async def test_resolve_work_dirs_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERRAFORM_WORK_DIRS", "/infra/prod,/infra/staging")
    from agents.iac.drift import resolve_terraform_work_dirs

    dirs = await resolve_terraform_work_dirs()
    assert dirs == ["/infra/prod", "/infra/staging"]


@pytest.mark.asyncio
async def test_schedule_drift_check_registers_job() -> None:
    from agents.iac.drift import schedule_drift_check

    with patch("agents.iac.drift.AsyncIOScheduler") as mock_scheduler_cls:
        mock_scheduler = MagicMock()
        mock_scheduler.running = False
        mock_scheduler_cls.return_value = mock_scheduler

        scheduler = schedule_drift_check()

    mock_scheduler.add_job.assert_called_once()
    mock_scheduler.start.assert_called_once()
    assert scheduler is mock_scheduler


@pytest.mark.asyncio
async def test_get_cost_and_usage_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")
    usage = await aws.get_cost_and_usage(
        date(2024, 5, 1),
        date(2024, 6, 1),
    )
    assert usage.total > 0
    assert len(usage.by_service) >= 5
