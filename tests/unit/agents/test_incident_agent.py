"""Tests for the incident agent (mocked Claude + external tools)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.llm_helpers import legacy_mock_to_completion
from agents.incident.agent import (
    IncidentAgent,
    IncidentTimeline,
    RemediationNotApprovedError,
)


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_block(name: str, tool_id: str, inputs: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", name=name, id=tool_id, input=inputs)


def _mock_response(*, stop_reason: str, content: list) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop_reason, content=content)


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> IncidentAgent:
    monkeypatch.setenv("MOCK_AWS", "true")
    return IncidentAgent()


@pytest.mark.asyncio
async def test_timeline_events_and_postmortem_markdown() -> None:
    timeline = IncidentTimeline(incident_id="inc-1")
    timeline.add_event("alert", "High error rate alarm fired")
    timeline.severity = "P2"
    doc = timeline.build_postmortem(
        impact="API errors elevated",
        root_cause="Bad deploy",
        contributing_factors=["Missing canary"],
        action_items=["Add canary gate"],
    )
    md = doc.to_markdown()
    assert "inc-1" in md
    assert "API errors elevated" in md
    assert "Bad deploy" in md
    assert "Missing canary" in md


@pytest.mark.asyncio
async def test_save_postmortem_to_s3(agent: IncidentAgent) -> None:
    timeline = IncidentTimeline(incident_id="inc-s3")
    doc = timeline.build_postmortem(impact="test", root_cause="test")

    with patch(
        "agents.incident.agent.aws.upload_file",
        new_callable=AsyncMock,
        return_value=True,
    ) as mock_upload:
        uri = await timeline.save_postmortem_to_s3(doc)

    assert uri.startswith("s3://")
    mock_upload.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_active_alarms_mock(agent: IncidentAgent) -> None:
    result = await agent.list_active_alarms()
    assert result["count"] >= 1
    assert result["alarms"][0]["state_value"] == "ALARM"


@pytest.mark.asyncio
async def test_get_recent_logs_mock(agent: IncidentAgent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_AWS", "true")
    agent._timeline = IncidentTimeline(incident_id="inc-logs")
    result = await agent.get_recent_logs(["api", "worker"], time_range_minutes=15)
    assert "api" in result["logs"]
    assert "worker" in result["logs"]


@pytest.mark.asyncio
async def test_execute_runbook_step_safe_restart(agent: IncidentAgent) -> None:
    agent._timeline = IncidentTimeline(incident_id="inc-rem")
    result = await agent.execute_runbook_step(
        {"action": "restart_ecs_service", "cluster": "prod", "service": "api"}
    )
    assert result["status"] == "success"
    assert result["action"] == "restart_ecs_service"


@pytest.mark.asyncio
async def test_execute_runbook_step_destructive_requires_approval(agent: IncidentAgent) -> None:
    agent._approval_granted = False
    with pytest.raises(RemediationNotApprovedError):
        await agent.execute_runbook_step({"action": "terminate_instances", "resource": "i-123"})

    denied = await agent._dispatch_tool(
        "execute_runbook_step",
        {"step": {"action": "terminate_instances"}},
    )
    assert denied.get("requires_approval") is True


@pytest.mark.asyncio
async def test_create_pagerduty_incident_mock(agent: IncidentAgent) -> None:
    agent._timeline = IncidentTimeline(incident_id="inc-pd")
    result = await agent.create_pagerduty_incident(
        "API down",
        "critical",
        "5xx spike on /health",
    )
    assert "incident_id" in result
    assert result["title"] == "API down"


@pytest.mark.asyncio
async def test_create_war_room(agent: IncidentAgent) -> None:
    agent._timeline = IncidentTimeline(incident_id="inc-war")
    agent._severity = "P1"

    with (
        patch(
            "agents.incident.agent.slack.create_channel",
            new_callable=AsyncMock,
            return_value="CINCIDENT",
        ),
        patch(
            "agents.incident.agent.slack.send_message",
            new_callable=AsyncMock,
            return_value="123.456",
        ),
        patch(
            "agents.incident.agent.slack.invite_users",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await agent.create_war_room(incident_title="Production API outage")

    assert result["channel_id"] == "CINCIDENT"
    assert result["channel_name"].startswith("incident-")


@pytest.mark.asyncio
async def test_lookup_runbook_db_error(agent: IncidentAgent) -> None:
    mock_store = MagicMock()
    mock_store.search = AsyncMock(side_effect=RuntimeError("no database"))
    with patch.object(agent, "_runbook_store", return_value=mock_store):
        result = await agent.lookup_runbook(["error", "5xx"])
    assert result["matches"] == []
    assert "error" in result


@pytest.mark.asyncio
async def test_run_triage_loop(agent: IncidentAgent) -> None:
    responses = [
        _mock_response(
            stop_reason="tool_use",
            content=[
                _tool_block("list_active_alarms", "t1", {}),
                _tool_block(
                    "get_recent_logs",
                    "t2",
                    {"services": ["api"], "time_range_minutes": 30},
                ),
            ],
        ),
        _mock_response(
            stop_reason="end_turn",
            content=[_text_block("Classified as P2. Partial degradation on API.")],
        ),
    ]

    with patch.object(
        agent._client,
        "complete",
        AsyncMock(side_effect=[legacy_mock_to_completion(r) for r in responses]),
    ):
        result = await agent.run(
            {
                "intent_type": "incident_triage",
                "intent": "Investigate high error rate",
                "params": {"services": ["api"]},
            }
        )

    assert result["status"] == "completed"
    assert result["agent"] == "incident"
    assert len(result["timeline"]) >= 2


@pytest.mark.asyncio
async def test_draft_postmortem(agent: IncidentAgent) -> None:
    agent._timeline = IncidentTimeline(incident_id="inc-pm")
    agent._timeline.add_event("resolved", "Service recovered")

    pm_response = _mock_response(
        stop_reason="end_turn",
        content=[
            _text_block(
                json.dumps(
                    {
                        "impact": "Users saw 5xx",
                        "root_cause": "Config drift",
                        "contributing_factors": ["No drift check"],
                        "action_items": ["Enable drift detection"],
                    }
                )
            )
        ],
    )

    with (
        patch.object(
            agent._client,
            "complete",
            AsyncMock(return_value=legacy_mock_to_completion(pm_response)),
        ),
        patch(
            "agents.incident.agent.aws.upload_file",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        result = await agent.draft_postmortem("inc-pm")

    assert "s3_uri" in result
    assert "Config drift" in result["markdown"]
