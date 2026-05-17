"""Exercise AWS tool live code paths with a mocked aioboto3 session."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tools import aws


@pytest.fixture
def live_aws(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Disable mock mode and provide a fake aioboto3 session."""
    monkeypatch.setenv("MOCK_AWS", "false")
    session = MagicMock()
    monkeypatch.setattr(aws, "_aws_session", lambda: session)
    return session


def _client_cm(client: AsyncMock):
    @asynccontextmanager
    async def _cm(*_args, **_kwargs):
        yield client

    return _cm


@pytest.mark.asyncio
async def test_query_logs_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.start_query = AsyncMock(return_value={"queryId": "q-1"})
    client.get_query_results = AsyncMock(
        return_value={
            "status": "Complete",
            "results": [
                [
                    {"field": "@timestamp", "value": "2024-01-01T00:00:00.000Z"},
                    {"field": "@message", "value": "hello"},
                    {"field": "@logStream", "value": "stream-1"},
                ]
            ],
        }
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    events = await aws.query_logs("/group", "fields @message", start, end, limit=5)

    assert len(events) == 1
    assert events[0].message == "hello"


@pytest.mark.asyncio
async def test_get_log_groups_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    paginator = MagicMock()

    async def _paginate(**_kwargs):
        yield {"logGroups": [{"logGroupName": "/aws/lambda/api"}]}

    paginator.paginate = _paginate
    client.get_paginator = MagicMock(return_value=paginator)
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    groups = await aws.get_log_groups(prefix="/aws/")
    assert groups == ["/aws/lambda/api"]


@pytest.mark.asyncio
async def test_get_metric_statistics_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.get_metric_statistics = AsyncMock(
        return_value={
            "Datapoints": [
                {
                    "Timestamp": datetime(2024, 1, 1, 12, 0, tzinfo=timezone.utc),
                    "Average": 1.5,
                    "Unit": "Count",
                }
            ]
        }
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    data = await aws.get_metric_statistics(
        "AWS/Lambda",
        "Invocations",
        {"FunctionName": "api"},
        start,
        end,
        period=300,
        statistics=["Average"],
    )
    assert data.namespace == "AWS/Lambda"
    assert len(data.datapoints) == 1


@pytest.mark.asyncio
async def test_list_alarms_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.describe_alarms = AsyncMock(
        return_value={
            "MetricAlarms": [
                {
                    "AlarmName": "cpu-high",
                    "StateValue": "ALARM",
                    "MetricName": "CPUUtilization",
                    "Namespace": "AWS/EC2",
                }
            ]
        }
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    alarms = await aws.list_alarms(state_filter="ALARM")
    assert alarms[0].alarm_name == "cpu-high"


@pytest.mark.asyncio
async def test_s3_upload_download_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.put_object = AsyncMock()
    client.get_object = AsyncMock(
        return_value={"Body": MagicMock(read=AsyncMock(return_value=b"payload"))}
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    ok = await aws.upload_file("bucket", "key.txt", "payload")
    assert ok is True
    content = await aws.download_file("bucket", "key.txt")
    assert content == "payload"


@pytest.mark.asyncio
async def test_ssm_run_command_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.send_command = AsyncMock(return_value={"Command": {"CommandId": "cmd-1"}})
    client.list_command_invocations = AsyncMock(
        return_value={
            "CommandInvocations": [
                {
                    "Status": "Success",
                    "CommandPlugins": [{"Output": "ok", "StandardErrorContent": ""}],
                }
            ]
        }
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    with patch("tools.aws.asyncio.sleep", new_callable=AsyncMock):
        result = await aws.run_command(["i-123"], ["echo hi"])
    assert result.status == "Success"


@pytest.mark.asyncio
async def test_get_parameter_boto_path(live_aws: MagicMock) -> None:
    client = AsyncMock()
    client.get_parameter = AsyncMock(
        return_value={"Parameter": {"Value": "secret-value"}}
    )
    live_aws.client = MagicMock(side_effect=_client_cm(client))

    value = await aws.get_parameter("/devops_agent/config")
    assert value == "secret-value"
