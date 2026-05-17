"""Tests for the metrics agent and summarizer (mocked Claude + AWS)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.observability.metrics import (
    BaselineComparison,
    HealthVerdict,
    MetricsAgent,
    MetricsSummarizer,
    ServiceHealthSummary,
    sparkline,
    schedule_daily_health_report,
)
from tests.llm_helpers import legacy_mock_to_completion
from tools.aws import MetricAnomalyData, MetricData, MetricDatapoint


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_id: str, inputs: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inputs)


def _mock_response(*, stop_reason: str, content: list) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=content)


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> MetricsAgent:
    monkeypatch.setenv("MOCK_AWS", "true")
    return MetricsAgent()


def test_sparkline_renders_block_chars() -> None:
    chart = sparkline([1.0, 2.0, 5.0, 3.0])
    assert len(chart) == 4
    assert all(c in "▁▂▃▄▅▆▇█" for c in chart)


@pytest.mark.asyncio
async def test_get_cloudwatch_metric_mock(agent: MetricsAgent) -> None:
    series = await agent.get_cloudwatch_metric(
        "AWS/ECS",
        "CPUUtilization",
        {"ServiceName": "api"},
        period_minutes=5,
        stat="Average",
        time_range_hours=2,
    )
    assert series.namespace == "AWS/ECS"
    assert series.latest_value is not None
    assert len(series.values) >= 1


@pytest.mark.asyncio
async def test_list_dashboards_grafana_stub(
    agent: MetricsAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GRAFANA_URL", "https://grafana.example.com")
    dashboards = await agent.list_dashboards()
    assert any(d.source == "grafana" for d in dashboards)
    assert dashboards[0].url.startswith("https://grafana.example.com")


@pytest.mark.asyncio
async def test_get_alarm_status_mock(agent: MetricsAgent) -> None:
    report = await agent.get_alarm_status()
    assert report.alarm_count >= 1
    assert len(report.in_alarm) >= 1


@pytest.mark.asyncio
async def test_compare_metric_to_baseline_mock(agent: MetricsAgent) -> None:
    comparison = await agent.compare_metric_to_baseline(
        "TargetResponseTime",
        namespace="AWS/ApplicationELB",
        dimensions={"LoadBalancer": "app/test"},
    )
    assert isinstance(comparison, BaselineComparison)
    assert comparison.metric_name == "TargetResponseTime"


@pytest.mark.asyncio
async def test_get_service_health_summary_mock(agent: MetricsAgent) -> None:
    summary = await agent.get_service_health_summary("devops-agent-api")
    assert isinstance(summary, ServiceHealthSummary)
    assert summary.service_name == "devops-agent-api"
    assert summary.cpu is not None
    assert summary.memory is not None


@pytest.mark.asyncio
async def test_detect_metric_anomaly_mock(agent: MetricsAgent) -> None:
    result = await agent.detect_metric_anomaly(
        "AWS/ECS",
        "CPUUtilization",
        {"ServiceName": "api"},
        sensitivity="medium",
    )
    assert result.namespace == "AWS/ECS"
    assert result.sensitivity == "medium"
    assert result.latest_value is not None


@pytest.mark.asyncio
async def test_run_agentic_loop(agent: MetricsAgent) -> None:
    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[
                _tool_block(
                    "get_service_health_summary",
                    "t1",
                    {"service_name": "devops-agent-api"},
                ),
            ],
        ),
        _mock_response(
            stop_reason="end_turn",
            content=[_text_block("API is healthy with normal CPU.")],
        ),
    ]

    with patch.object(
        agent._client,
        "complete",
        AsyncMock(side_effect=[legacy_mock_to_completion(r) for r in responses]),
    ):
        result = await agent.run(
            {
                "intent_type": "observe_metrics",
                "intent": "How is devops-agent-api doing?",
            }
        )

    assert result["status"] == "completed"
    assert "healthy" in result["message"].lower() or result["message"]


@pytest.mark.asyncio
async def test_daily_health_report_posts_slack(
    agent: MetricsAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPS_SLACK_CHANNEL", "C-metrics")
    monkeypatch.setenv("REGISTERED_SERVICES", "devops-agent-api")

    summarizer = MetricsSummarizer(agent=agent)
    with patch(
        "agents.observability.metrics.slack.send_message",
        new_callable=AsyncMock,
        return_value="123.456",
    ) as mock_slack:
        report = await summarizer.daily_health_report()

    assert report["posted"] is True
    assert len(report["services"]) == 1
    mock_slack.assert_awaited_once()


@pytest.mark.asyncio
async def test_alert_webhook_handler_enriches_and_posts(
    agent: MetricsAgent, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPS_SLACK_CHANNEL", "C-alerts")

    payload = {
        "AlarmName": "opsagent-high-error-rate",
        "NewStateValue": "ALARM",
        "NewStateReason": "Threshold crossed",
        "Trigger": {
            "Namespace": "AWS/Lambda",
            "MetricName": "Errors",
            "Dimensions": [{"name": "FunctionName", "value": "devops-agent-api"}],
        },
    }

    summarizer = MetricsSummarizer(agent=agent)
    with patch(
        "agents.observability.metrics.slack.send_message",
        new_callable=AsyncMock,
        return_value="999.000",
    ) as mock_slack:
        result = await summarizer.alert_webhook_handler(payload)

    assert result["posted"] is True
    assert result["alarm_name"] == "opsagent-high-error-rate"
    mock_slack.assert_awaited_once()
    call_text = mock_slack.await_args.args[1]
    assert "CloudWatch alarm" in call_text


@pytest.mark.asyncio
async def test_schedule_daily_health_report_registers_job() -> None:
    with patch("agents.observability.metrics.AsyncIOScheduler") as mock_scheduler_cls:
        mock_scheduler = MagicMock()
        mock_scheduler.running = False
        mock_scheduler_cls.return_value = mock_scheduler

        scheduler = schedule_daily_health_report()

    mock_scheduler.add_job.assert_called_once()
    mock_scheduler.start.assert_called_once()
    assert scheduler is mock_scheduler


@pytest.mark.asyncio
async def test_get_metric_anomaly_band_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import aws

    monkeypatch.setenv("MOCK_AWS", "true")
    end = datetime.now(timezone.utc)
    start = end.replace(hour=max(end.hour - 1, 0))
    band = await aws.get_metric_anomaly_band(
        "AWS/ECS",
        "CPUUtilization",
        {"ServiceName": "api"},
        start,
        end,
        period=300,
        sensitivity="high",
    )
    assert isinstance(band, MetricAnomalyData)
    assert band.is_anomalous is True or band.is_anomalous is False
