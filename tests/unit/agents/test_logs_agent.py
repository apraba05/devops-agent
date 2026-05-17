"""Tests for CloudWatch log analysis agent and helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agents.observability.logs import (
    LogAnalysisAgent,
    LogAnomalyDetector,
    build_insights_query,
    parse_natural_time_range,
    time_window,
)
from tests.llm_helpers import legacy_mock_to_completion
from tools.aws import LogEvent


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_id: str, inputs: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inputs)


def _mock_response(*, stop_reason: str, content: list) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=content)


@pytest.fixture
def agent() -> LogAnalysisAgent:
    return LogAnalysisAgent()


def test_build_insights_query_5xx() -> None:
    query = build_insights_query("show me all 5xx errors in the last hour")
    assert "5[0-9]{2}" in query
    assert "filter" in query


def test_build_insights_query_errors() -> None:
    query = build_insights_query("find exceptions in api logs")
    assert "error" in query.lower() or "exception" in query.lower()


def test_parse_natural_time_range_last_hour() -> None:
    end = datetime(2026, 5, 16, 15, 0, tzinfo=timezone.utc)
    start, resolved_end = parse_natural_time_range("last hour", end=end)
    assert resolved_end == end
    assert (end - start) == timedelta(hours=1)


def test_time_window_prefers_natural() -> None:
    end = datetime(2026, 5, 16, 12, 0, tzinfo=timezone.utc)
    with patch(
        "agents.observability.logs.parse_natural_time_range",
        return_value=(end - timedelta(minutes=30), end),
    ):
        start, resolved = time_window(minutes=60, natural="last 30 minutes")
    assert (resolved - start) == timedelta(minutes=30)


@pytest.mark.asyncio
async def test_list_log_groups_mock(agent: LogAnalysisAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")
    result = await agent.list_log_groups()
    assert result["count"] >= 1
    assert "/aws/lambda" in result["log_groups"][0]


@pytest.mark.asyncio
async def test_get_error_summary_groups_patterns(agent: LogAnalysisAgent) -> None:
    now = datetime.now(timezone.utc)
    events = [
        LogEvent(
            timestamp=now,
            message='{"level":"ERROR","msg":"Connection timeout id=12345"}',
        ),
        LogEvent(
            timestamp=now,
            message='{"level":"ERROR","msg":"Connection timeout id=67890"}',
        ),
        LogEvent(timestamp=now, message='{"level":"WARN","msg":"Retry 1/3"}'),
    ]

    with patch(
        "agents.observability.logs.aws.query_logs",
        new_callable=AsyncMock,
        return_value=events,
    ):
        summary = await agent.get_error_summary("/devops_agent/application")

    assert summary["error_count"] == 2
    assert summary["warn_count"] == 1
    assert summary["top_patterns"][0]["count"] == 2


@pytest.mark.asyncio
async def test_get_request_metrics(agent: LogAnalysisAgent) -> None:
    now = datetime.now(timezone.utc)
    events = [
        LogEvent(
            timestamp=now,
            message='GET /api/v1/users status=200 duration=45ms',
        ),
        LogEvent(
            timestamp=now,
            message='GET /api/v1/orders status=503 duration=1200ms',
        ),
    ]

    with patch(
        "agents.observability.logs.aws.query_logs",
        new_callable=AsyncMock,
        return_value=events,
    ):
        metrics = await agent.get_request_metrics("/devops_agent/application")

    assert metrics["request_count"] == 2
    assert metrics["error_rate_pct"] == 50.0
    assert metrics["latency_p50_ms"] is not None


@pytest.mark.asyncio
async def test_correlate_across_services(agent: LogAnalysisAgent) -> None:
    now = datetime.now(timezone.utc)
    events = [
        LogEvent(timestamp=now, message="ERROR upstream unavailable"),
    ]

    with patch(
        "agents.observability.logs.aws.query_logs",
        new_callable=AsyncMock,
        return_value=events,
    ):
        result = await agent.correlate_across_services(
            ["api", "worker"],
            time_range_minutes=30,
        )

    assert "api" in result["errors_by_service"]
    assert "worker" in result["errors_by_service"]


@pytest.mark.asyncio
async def test_run_agentic_loop(agent: LogAnalysisAgent) -> None:
    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[_tool_block("get_error_summary", "t1", {"log_group": "/ops/app"})],
        ),
        _mock_response(
            stop_reason="end_turn",
            content=[_text_block("1) Elevated errors 2) DB timeout 3) api 4) scale pool")],
        ),
    ]

    with (
        patch.object(
            agent._client,
            "complete",
            AsyncMock(side_effect=[legacy_mock_to_completion(r) for r in responses]),
        ),
        patch.object(
            agent,
            "get_error_summary",
            new_callable=AsyncMock,
            return_value={"error_count": 3},
        ),
    ):
        result = await agent.run(
            {
                "intent_type": "observe_logs",
                "intent": "Why are API errors spiking?",
                "params": {"log_group": "/ops/app"},
            }
        )

    assert result["status"] == "completed"
    assert "Elevated errors" in result["message"]


@pytest.mark.asyncio
async def test_log_anomaly_detector_spike_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPS_SLACK_CHANNEL", "C-alerts")
    now = datetime.now(timezone.utc)
    many_errors = [
        LogEvent(timestamp=now, message="ERROR failure") for _ in range(30)
    ]
    few_baseline = [LogEvent(timestamp=now, message="ERROR x")]

    detector = LogAnomalyDetector(spike_multiplier=3.0)

    async def _fake_query(
        log_group: str,
        query: str,
        start: datetime,
        end: datetime,
        limit: int = 100,
    ) -> list[LogEvent]:
        if (end - start) <= timedelta(minutes=10):
            return many_errors[:limit]
        return few_baseline[:limit]

    with (
        patch("agents.observability.logs.aws.query_logs", side_effect=_fake_query),
        patch(
            "agents.observability.logs.slack.send_message",
            new_callable=AsyncMock,
        ) as mock_slack,
    ):
        report = await detector.check_log_group("/aws/lambda/api")

    assert report is not None
    assert report.spike_ratio >= 3.0
    assert report.alerted is True
    mock_slack.assert_awaited_once()


@pytest.mark.asyncio
async def test_log_anomaly_no_alert_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPS_SLACK_CHANNEL", "C-alerts")
    now = datetime.now(timezone.utc)
    events = [LogEvent(timestamp=now, message="ERROR once")]

    detector = LogAnomalyDetector(spike_multiplier=10.0)

    with (
        patch(
            "agents.observability.logs.aws.query_logs",
            new_callable=AsyncMock,
            return_value=events,
        ),
        patch(
            "agents.observability.logs.slack.send_message",
            new_callable=AsyncMock,
        ) as mock_slack,
    ):
        report = await detector.check_log_group("/aws/lambda/api")

    assert report is not None
    assert report.alerted is False
    mock_slack.assert_not_awaited()
