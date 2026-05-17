"""Tests for AWS tools (mock mode)."""

import os
from datetime import date, datetime, timezone

import pytest

from tools import aws


@pytest.fixture(autouse=True)
def mock_aws_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")


@pytest.mark.asyncio
async def test_query_logs_mock() -> None:
    events = await aws.query_logs(
        "/devops_agent/application",
        "fields @timestamp, @message | filter level = 'ERROR'",
        datetime(2024, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 1, 2, tzinfo=timezone.utc),
    )
    assert len(events) >= 1
    assert events[0].message


@pytest.mark.asyncio
async def test_get_log_groups_with_prefix() -> None:
    groups = await aws.get_log_groups(prefix="/aws/")
    assert all(g.startswith("/aws/") for g in groups)


@pytest.mark.asyncio
async def test_get_metric_statistics_mock() -> None:
    data = await aws.get_metric_statistics(
        "AWS/Lambda",
        "Errors",
        {"FunctionName": "devops-agent-api"},
        datetime(2024, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 1, 2, tzinfo=timezone.utc),
        period=300,
        statistics=["Average"],
    )
    assert data.namespace == "AWS/Lambda"
    assert len(data.datapoints) == 1


@pytest.mark.asyncio
async def test_list_alarms_filter() -> None:
    alarms = await aws.list_alarms(state_filter="ALARM")
    assert len(alarms) == 1
    assert alarms[0].state_value == "ALARM"


@pytest.mark.asyncio
async def test_describe_alarm_mock() -> None:
    detail = await aws.describe_alarm("opsagent-high-error-rate")
    assert detail.threshold == 10.0


@pytest.mark.asyncio
async def test_list_running_instances_mock() -> None:
    instances = await aws.list_running_instances()
    assert all(i.state == "running" for i in instances)


@pytest.mark.asyncio
async def test_get_cost_forecast_mock() -> None:
    forecast = await aws.get_cost_forecast(
        date(2024, 6, 1),
        date(2024, 9, 1),
    )
    assert forecast.currency == "USD"
    assert forecast.total > 0


@pytest.mark.asyncio
async def test_s3_mock() -> None:
    assert await aws.upload_file("opsagent-artifacts", "test.txt", "hello") is True
    content = await aws.download_file("opsagent-artifacts", "test.txt")
    assert "mock" in content
    keys = await aws.list_objects("opsagent-artifacts", "artifacts/")
    assert len(keys) >= 1


@pytest.mark.asyncio
async def test_ssm_mock() -> None:
    result = await aws.run_command(
        ["i-0abc123def4567890"],
        ["echo hello"],
    )
    assert result.status == "Success"
    param = await aws.get_parameter("/devops_agent/config/api_url")
    assert "mock-value" in param


def test_is_mock_mode() -> None:
    assert aws.is_mock_mode() is True
