"""PagerDuty Events API v2 and REST API async wrapper (httpx)."""

from __future__ import annotations

import enum
import os
from datetime import datetime, timezone
from typing import Any

import httpx
import structlog
from pydantic import BaseModel

logger = structlog.get_logger(__name__)

EVENTS_API_URL = "https://events.pagerduty.com/v2/enqueue"
REST_API_BASE = "https://api.pagerduty.com"
DEFAULT_TIMEOUT_SECONDS = float(os.environ.get("PAGERDUTY_TIMEOUT_SECONDS", "30"))


# ---------------------------------------------------------------------------
# Enums & models
# ---------------------------------------------------------------------------


class Severity(str, enum.Enum):
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class IncidentResource(BaseModel):
    id: str
    name: str
    status: str
    conclusion: str | None = None
    created_at: datetime
    duration_seconds: float | None = None
    url: str = ""


class OncallEntry(BaseModel):
    id: str
    name: str
    status: str = "on_call"
    conclusion: str | None = None
    created_at: datetime
    duration_seconds: float | None = None
    url: str = ""
    email: str | None = None
    schedule_id: str | None = None


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


class PagerDutyAPIError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _api_key() -> str:
    key = os.environ.get("PAGERDUTY_API_KEY", "").strip()
    if not key:
        raise RuntimeError("PAGERDUTY_API_KEY environment variable is not set")
    return key


def _rest_headers() -> dict[str, str]:
    return {
        "Authorization": f"Token token={_api_key()}",
        "Accept": "application/vnd.pagerduty+json;version=2",
        "Content-Type": "application/json",
    }


async def _events_post(payload: dict[str, Any]) -> dict[str, Any]:
    logger.info(
        "pagerduty_events_call",
        event_action=payload.get("event_action"),
        severity=payload.get("payload", {}).get("severity"),
    )
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS) as client:
        response = await client.post(EVENTS_API_URL, json=payload)
        response.raise_for_status()
        data = response.json()

    if data.get("status") != "success":
        raise PagerDutyAPIError(data.get("message", "events_api_error"))

    logger.info("pagerduty_events_success", dedup_key=data.get("dedup_key"))
    return data


async def _rest_request(
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{REST_API_BASE}{path}"
    logger.info("pagerduty_rest_call", method=method, path=path)

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS) as client:
        response = await client.request(
            method,
            url,
            headers=_rest_headers(),
            json=json,
        )
        if response.status_code >= 400:
            raise PagerDutyAPIError(
                response.text,
                status_code=response.status_code,
            )
        if response.status_code == 204:
            return {}
        return response.json()


def _incident_url(incident_id: str) -> str:
    return f"https://app.pagerduty.com/incidents/{incident_id}"


def _parse_incident(incident: dict[str, Any]) -> IncidentResource:
    created_raw = incident.get("created_at")
    created = (
        datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
        if created_raw
        else datetime.now(timezone.utc)
    )
    resolved_raw = incident.get("resolved_at")
    duration = None
    if resolved_raw:
        resolved = datetime.fromisoformat(resolved_raw.replace("Z", "+00:00"))
        duration = (resolved - created).total_seconds()

    return IncidentResource(
        id=incident["id"],
        name=incident.get("title", incident.get("summary", "")),
        status=incident.get("status", "unknown"),
        conclusion=incident.get("resolve_reason"),
        created_at=created,
        duration_seconds=duration,
        url=incident.get("html_url", _incident_url(incident["id"])),
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def create_incident(
    title: str,
    severity: Severity,
    body: str,
    service_key: str,
) -> str:
    """Trigger an incident via Events API v2; returns dedup_key / incident key."""
    payload = {
        "routing_key": service_key,
        "event_action": "trigger",
        "dedup_key": f"devops-agent-{title[:80]}",
        "payload": {
            "summary": title,
            "severity": severity.value,
            "source": "devops-agent",
            "custom_details": {"body": body},
        },
    }
    data = await _events_post(payload)
    incident_id = data.get("dedup_key") or data.get("incident_key") or ""
    if not incident_id:
        raise PagerDutyAPIError("missing incident identifier in events response")
    return str(incident_id)


async def resolve_incident(
    incident_id: str,
    resolution_note: str,
    *,
    service_key: str | None = None,
) -> bool:
    """Resolve via Events API (dedup_key) and REST; optional service_key overrides routing key."""
    routing_key = service_key or os.environ.get("PAGERDUTY_ROUTING_KEY", "").strip()
    if routing_key:
        await _events_post(
            {
                "routing_key": routing_key,
                "event_action": "resolve",
                "dedup_key": incident_id,
                "payload": {"summary": resolution_note},
            }
        )
    else:
        logger.warning(
            "pagerduty_resolve_skipped_events",
            reason="no routing key; using REST only",
        )

    try:
        await _rest_request(
            "PUT",
            f"/incidents/{incident_id}",
            json={
                "incident": {
                    "type": "incident_reference",
                    "status": "resolved",
                }
            },
        )
        if resolution_note:
            await add_note(incident_id, resolution_note)
    except PagerDutyAPIError:
        if routing_key:
            return True
        raise
    return True


async def list_oncall(schedule_id: str) -> list[OncallEntry]:
    """Return users currently on call for the given schedule."""
    data = await _rest_request(
        "GET",
        f"/oncalls?schedule_ids[]={schedule_id}&time_zone=UTC",
    )
    now = datetime.now(timezone.utc)
    entries: list[OncallEntry] = []
    seen: set[str] = set()

    for oncall in data.get("oncalls", []):
        user = oncall.get("user", {})
        user_id = user.get("id", "")
        if not user_id or user_id in seen:
            continue
        seen.add(user_id)
        entries.append(
            OncallEntry(
                id=user_id,
                name=user.get("summary", user.get("name", "")),
                status="on_call",
                created_at=now,
                url=user.get("html_url", ""),
                email=user.get("email"),
                schedule_id=schedule_id,
            )
        )
    return entries


async def add_note(incident_id: str, note: str) -> bool:
    await _rest_request(
        "POST",
        f"/incidents/{incident_id}/notes",
        json={"note": {"content": note}},
    )
    return True


async def get_incident(incident_id: str) -> IncidentResource:
    """Fetch incident details (helper for agents)."""
    data = await _rest_request("GET", f"/incidents/{incident_id}")
    return _parse_incident(data.get("incident", data))
