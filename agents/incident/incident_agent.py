"""Backward-compatible re-export of the incident agent implementation."""

from agents.incident.agent import (
    AgentResult,
    IncidentAgent,
    IncidentTimeline,
    PostmortemDocument,
    RemediationNotApprovedError,
    TimelineEvent,
)

__all__ = [
    "AgentResult",
    "IncidentAgent",
    "IncidentTimeline",
    "PostmortemDocument",
    "RemediationNotApprovedError",
    "TimelineEvent",
]
