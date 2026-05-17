"""Tests for PagerDuty tools (mocked httpx)."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

import tools.pagerduty as pagerduty


@pytest.mark.asyncio
async def test_create_incident() -> None:
    with patch.object(
        pagerduty,
        "_events_post",
        new_callable=AsyncMock,
        return_value={"status": "success", "dedup_key": "dedup-abc"},
    ):
        incident_id = await pagerduty.create_incident(
            "API down",
            pagerduty.Severity.CRITICAL,
            "502 errors on /health",
            "routing-key-123",
        )

    assert incident_id == "dedup-abc"


@pytest.mark.asyncio
async def test_resolve_incident_with_routing_key() -> None:
    with (
        patch.object(pagerduty, "_events_post", new_callable=AsyncMock) as mock_events,
        patch.object(pagerduty, "_rest_request", new_callable=AsyncMock) as mock_rest,
        patch.object(pagerduty, "add_note", new_callable=AsyncMock) as mock_note,
    ):
        ok = await pagerduty.resolve_incident(
            "dedup-abc",
            "Fixed by rolling back",
            service_key="routing-key-123",
        )

    assert ok is True
    mock_events.assert_awaited_once()
    mock_rest.assert_awaited()
    mock_note.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_oncall() -> None:
    with patch.object(
        pagerduty,
        "_rest_request",
        new_callable=AsyncMock,
        return_value={
            "oncalls": [
                {
                    "user": {
                        "id": "PUSER1",
                        "summary": "Alice",
                        "email": "alice@example.com",
                        "html_url": "https://pagerduty.com/users/PUSER1",
                    }
                }
            ]
        },
    ):
        entries = await pagerduty.list_oncall("PSCHED1")

    assert len(entries) == 1
    assert entries[0].name == "Alice"
    assert entries[0].email == "alice@example.com"
    assert entries[0].schedule_id == "PSCHED1"


@pytest.mark.asyncio
async def test_add_note() -> None:
    with patch.object(pagerduty, "_rest_request", new_callable=AsyncMock, return_value={}):
        ok = await pagerduty.add_note("PINC123", "Investigating root cause")

    assert ok is True


@pytest.mark.asyncio
async def test_get_incident() -> None:
    now = datetime.now(timezone.utc).isoformat()
    with patch.object(
        pagerduty,
        "_rest_request",
        new_callable=AsyncMock,
        return_value={
            "incident": {
                "id": "PINC123",
                "title": "API down",
                "status": "triggered",
                "created_at": now,
                "html_url": "https://app.pagerduty.com/incidents/PINC123",
            }
        },
    ):
        incident = await pagerduty.get_incident("PINC123")

    assert incident.id == "PINC123"
    assert incident.name == "API down"
    assert incident.status == "triggered"
