"""Incident response agent — triage, runbooks, war rooms, and postmortems."""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from anthropic.types import ToolParam

from orchestrator.llm import LLMClient, get_llm_client, run_tool_loop
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

import tools.aws as aws
import tools.github as github
import tools.slack as slack
from agents.observability.logs import LogAnalysisAgent
from agents.observability.metrics import MetricsAgent

logger = structlog.get_logger(__name__)

MAX_ITERATIONS = 15
POSTMORTEM_S3_BUCKET = os.environ.get("DEVOPS_AGENT_POSTMORTEM_BUCKET", "devops-agent-postmortems")

SAFE_RUNBOOK_ACTIONS = frozenset(
    {
        "restart_ecs_service",
        "list_active_alarms",
        "get_recent_logs",
        "scale_asg",
    }
)

DESTRUCTIVE_RUNBOOK_ACTIONS = frozenset(
    {
        "terminate_instances",
        "purge_queue",
        "flush_cache",
        "disable_alarm",
    }
)


class RemediationNotApprovedError(RuntimeError):
    """Raised when a destructive remediation step runs without approval."""


class AgentResult(BaseModel):
    """Compatible with orchestrator TaskResult.output shape."""

    status: str
    agent: str = "incident"
    message: str = ""
    output: dict[str, Any] = Field(default_factory=dict)


@dataclass
class TimelineEvent:
    event_type: str
    message: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class PostmortemDocument(BaseModel):
    incident_id: str
    impact: str
    root_cause: str
    contributing_factors: list[str] = Field(default_factory=list)
    action_items: list[str] = Field(default_factory=list)
    timeline: list[dict[str, Any]] = Field(default_factory=list)
    severity: str = "unknown"

    def to_markdown(self) -> str:
        lines = [
            f"# Postmortem: {self.incident_id}",
            "",
            f"**Severity:** {self.severity}",
            "",
            "## Impact",
            self.impact,
            "",
            "## Root cause",
            self.root_cause,
            "",
            "## Contributing factors",
        ]
        lines.extend(f"- {item}" for item in self.contributing_factors or ["_None documented_"])
        lines.extend(["", "## Action items"])
        lines.extend(f"- {item}" for item in self.action_items or ["_None documented_"])
        lines.extend(["", "## Timeline"])
        for event in self.timeline:
            lines.append(
                f"- `{event.get('timestamp', '')}` **{event.get('type', 'event')}**: "
                f"{event.get('message', '')}"
            )
        return "\n".join(lines)


class IncidentTimeline:
    """Mutable incident timeline used during triage and postmortems."""

    def __init__(self, incident_id: str) -> None:
        self.incident_id = incident_id
        self.severity: str = "unknown"
        self._events: list[TimelineEvent] = []

    def add_event(self, event_type: str, message: str) -> None:
        self._events.append(TimelineEvent(event_type=event_type, message=message))

    def build_postmortem(
        self,
        *,
        impact: str,
        root_cause: str,
        contributing_factors: list[str] | None = None,
        action_items: list[str] | None = None,
    ) -> PostmortemDocument:
        return PostmortemDocument(
            incident_id=self.incident_id,
            impact=impact,
            root_cause=root_cause,
            contributing_factors=contributing_factors or [],
            action_items=action_items or [],
            severity=self.severity,
            timeline=[
                {
                    "type": e.event_type,
                    "message": e.message,
                    "timestamp": e.timestamp.isoformat(),
                }
                for e in self._events
            ],
        )

    async def save_postmortem_to_s3(self, doc: PostmortemDocument) -> str:
        key = f"postmortems/{doc.incident_id}/{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.md"
        await aws.upload_file(POSTMORTEM_S3_BUCKET, key, doc.to_markdown())
        return f"s3://{POSTMORTEM_S3_BUCKET}/{key}"


TOOL_DEFINITIONS: list[ToolParam] = [
    {
        "name": "get_recent_logs",
        "description": "Correlate recent error logs across services.",
        "input_schema": {
            "type": "object",
            "properties": {
                "services": {"type": "array", "items": {"type": "string"}},
                "time_range_minutes": {"type": "integer"},
            },
            "required": ["services"],
        },
    },
    {
        "name": "get_metric_snapshot",
        "description": "CloudWatch health summary per service.",
        "input_schema": {
            "type": "object",
            "properties": {
                "services": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["services"],
        },
    },
    {
        "name": "list_recent_deployments",
        "description": "List recent GitHub Actions workflow runs.",
        "input_schema": {
            "type": "object",
            "properties": {"hours": {"type": "integer"}},
        },
    },
    {
        "name": "list_active_alarms",
        "description": "List CloudWatch alarms currently in ALARM state.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "lookup_runbook",
        "description": "Match symptom keywords to stored remediation runbooks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "symptom_keywords": {"type": "array", "items": {"type": "string"}},
                "symptoms": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "execute_runbook_step",
        "description": "Execute a single runbook remediation step.",
        "input_schema": {
            "type": "object",
            "properties": {"step": {"type": "object"}},
            "required": ["step"],
        },
    },
    {
        "name": "create_pagerduty_incident",
        "description": "Open a PagerDuty incident for escalation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "severity": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["title", "severity", "body"],
        },
    },
    {
        "name": "create_war_room",
        "description": "Create a Slack war-room channel for the incident.",
        "input_schema": {
            "type": "object",
            "properties": {
                "incident_title": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
    },
    {
        "name": "draft_postmortem",
        "description": "Generate a postmortem from the incident timeline.",
        "input_schema": {
            "type": "object",
            "properties": {"incident_id": {"type": "string"}},
            "required": ["incident_id"],
        },
    },
]

SYSTEM_PROMPT = """You are DevOps Agent's incident commander. When an alert fires:
1) Gather context (logs, metrics, recent deploys) before drawing conclusions.
2) Check if a runbook exists.
3) Classify severity: P1 (full outage), P2 (partial/degraded), P3 (non-critical).
4) For P1/P2: create PD incident and war room immediately.
5) For safe remediations (restart, scale): execute with user confirmation.
6) Always produce a timeline of events.
Never guess — use tools to verify before acting."""


class IncidentAgent:
    """Handles incident triage, runbook matching, and remediation."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        client = llm_client or get_llm_client()
        self._client = client
        self._session = session
        self._log_agent = LogAnalysisAgent(llm_client=client)
        self._metrics_agent = MetricsAgent(llm_client=client)
        self._store = None
        self._executor = None
        self._timeline: IncidentTimeline | None = None
        self._approval_granted = False
        self._severity = "unknown"
        self._params: dict[str, Any] = {}
        self._services: list[str] = []

    def _runbook_store(self) -> Any:
        if self._store is None:
            from agents.incident.runbooks import RunbookStore

            self._store = RunbookStore(self._session)
        return self._store

    def _runbook_executor(self) -> Any:
        if self._executor is None:
            from agents.incident.runbooks import RunbookExecutor

            self._executor = RunbookExecutor(self._session)
        return self._executor

    async def lookup_runbook(self, symptoms: list[str]) -> dict[str, Any]:
        """Match symptoms to runbooks; returns dict for tool/agent callers."""
        try:
            matches = await self._runbook_store().search(symptoms)
            return {
                "matches": [
                    {
                        "name": rb.name,
                        "trigger_patterns": rb.trigger_patterns,
                        "step_count": len(rb.steps),
                    }
                    for rb in matches
                ],
            }
        except Exception as exc:
            logger.warning("lookup_runbook_failed", error=str(exc))
            return {"matches": [], "error": str(exc)}

    async def list_active_alarms(self) -> dict[str, Any]:
        alarms = await aws.list_alarms(state_filter="ALARM")
        payload = [
            {
                "alarm_name": a.alarm_name,
                "state_value": a.state_value,
                "metric_name": a.metric_name,
                "namespace": a.namespace,
            }
            for a in alarms
        ]
        if self._timeline:
            self._timeline.add_event("alarms", f"Found {len(payload)} active alarms")
        return {"count": len(payload), "alarms": payload}

    async def get_recent_logs(
        self,
        services: list[str],
        time_range_minutes: int = 30,
    ) -> dict[str, Any]:
        correlated = await self._log_agent.correlate_across_services(
            service_names=services,
            time_range_minutes=time_range_minutes,
        )
        logs = correlated.get("errors_by_service", {})
        if self._timeline:
            self._timeline.add_event(
                "logs_correlated",
                f"Correlated logs for {len(services)} service(s)",
            )
        return {
            "logs": logs,
            "correlations": correlated.get("correlations", []),
            "time_range_minutes": time_range_minutes,
        }

    async def get_metric_snapshot(self, services: list[str]) -> dict[str, Any]:
        snapshots: dict[str, Any] = {}
        for service in services:
            summary = await self._metrics_agent.get_service_health_summary(service)
            snapshots[service] = summary.model_dump()
        if self._timeline:
            self._timeline.add_event(
                "metrics_snapshot",
                f"Health snapshot for {len(services)} service(s)",
            )
        return {"snapshots": snapshots}

    async def list_recent_deployments(self, hours: int = 4) -> dict[str, Any]:
        repos = list(self._params.get("repos") or [])
        if not repos:
            raw = os.environ.get("DEVOPS_AGENT_GITHUB_REPOS", "")
            repos = [r.strip() for r in raw.split(",") if r.strip()]

        deployments: list[dict[str, Any]] = []
        for repo in repos:
            try:
                workflows = await github.list_workflows(repo)
            except Exception as exc:
                logger.warning("list_workflows_failed", repo=repo, error=str(exc))
                continue
            for wf in workflows[:5]:
                try:
                    runs = await github.list_workflow_runs(repo, wf.id, limit=10)
                except Exception as exc:
                    continue
                for run in runs:
                    age = (datetime.now(timezone.utc) - run.created_at).total_seconds() / 3600
                    if age <= hours:
                        deployments.append(
                            {
                                "repo": repo,
                                "workflow": wf.name,
                                "run_id": run.id,
                                "status": run.status,
                                "conclusion": run.conclusion,
                                "created_at": run.created_at.isoformat(),
                            }
                        )
        if self._timeline:
            self._timeline.add_event(
                "deployments_listed",
                f"Found {len(deployments)} recent deployment(s)",
            )
        return {"hours": hours, "deployments": deployments}

    async def execute_runbook_step(self, step: dict[str, Any]) -> dict[str, Any]:
        action = step.get("action", "")
        if action in DESTRUCTIVE_RUNBOOK_ACTIONS and not self._approval_granted:
            raise RemediationNotApprovedError(
                f"Destructive action '{action}' requires approval"
            )

        if action == "restart_ecs_service":
            result = await aws.restart_ecs_service(
                step["cluster"],
                step["service"],
            )
            payload = {
                "status": result.status,
                "action": result.action,
                "resource": result.resource,
                "details": result.details,
            }
        elif action == "scale_asg":
            result = await aws.scale_asg(
                step["asg_name"],
                int(step.get("desired_capacity", step.get("desired", 1))),
            )
            payload = {
                "status": result.status,
                "action": result.action,
                "resource": result.resource,
            }
        elif action == "terminate_instances":
            payload = {
                "status": "skipped",
                "action": action,
                "resource": step.get("resource", ""),
                "details": {"reason": "use approval workflow"},
            }
        else:
            payload = {"status": "unknown_action", "action": action}

        if self._timeline:
            self._timeline.add_event("remediation", f"{action}: {payload.get('status')}")
        return payload

    async def create_pagerduty_incident(
        self,
        title: str,
        severity: str,
        body: str,
    ) -> dict[str, Any]:
        routing_key = os.environ.get("PAGERDUTY_ROUTING_KEY", "").strip()
        if routing_key and os.environ.get("PAGERDUTY_API_KEY"):
            from tools import pagerduty

            incident_id = await pagerduty.create_incident(
                title,
                pagerduty.Severity(severity.lower()),
                body,
                routing_key,
            )
        else:
            incident_id = f"mock-pd-{uuid.uuid4().hex[:8]}"

        if self._timeline:
            self._timeline.add_event("pagerduty", f"Opened incident: {title}")
        return {"incident_id": incident_id, "title": title, "severity": severity}

    async def create_war_room(
        self,
        summary: str = "",
        *,
        incident_title: str | None = None,
    ) -> dict[str, Any]:
        title = incident_title or summary or "incident"
        date_slug = datetime.now(timezone.utc).strftime("%Y%m%d")
        slug = re.sub(r"[^a-z0-9-]+", "-", title.lower()).strip("-")[:40]
        channel_name = f"incident-{date_slug}-{slug or 'ops'}"[:80]
        channel_id = await slack.create_channel(channel_name)
        body = summary or title
        await slack.send_message(
            channel_id,
            f":rotating_light: *Incident war room*\n{body}\nSeverity: `{self._severity}`",
        )
        oncall_ids = os.environ.get("INCIDENT_ONCALL_USER_IDS", "").split(",")
        oncall_ids = [u.strip() for u in oncall_ids if u.strip()]
        await slack.invite_users(channel_id, oncall_ids)

        if self._timeline:
            self._timeline.add_event("war_room", f"Created #{channel_name}")
        return {"channel_id": channel_id, "channel_name": channel_name}

    async def execute_runbook(
        self,
        runbook_name: str,
        context: dict[str, Any],
        channel_id: str,
        approval_gate: Any,
    ):
        from orchestrator.approval import ApprovalGate

        if not isinstance(approval_gate, ApprovalGate):
            raise TypeError("approval_gate must be ApprovalGate")
        runbook = await self._runbook_store().get(runbook_name)
        if runbook is None:
            raise ValueError(f"Runbook not found: {runbook_name}")
        return await self._runbook_executor().execute(
            runbook,
            context,
            channel_id,
            approval_gate,
        )

    async def draft_postmortem(self, incident_id: str) -> dict[str, Any]:
        timeline = self._timeline or IncidentTimeline(incident_id=incident_id)
        prompt = (
            "Draft a postmortem JSON with keys: impact, root_cause, "
            "contributing_factors (array), action_items (array). "
            f"Timeline events: {json.dumps(timeline._events, default=str)}"
        )
        response = await self._client.complete(
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1024,
            agent="incident",
        )
        text = response.text

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = {
                "impact": "See timeline",
                "root_cause": text[:500],
                "contributing_factors": [],
                "action_items": [],
            }

        doc = timeline.build_postmortem(
            impact=data.get("impact", ""),
            root_cause=data.get("root_cause", ""),
            contributing_factors=data.get("contributing_factors"),
            action_items=data.get("action_items"),
        )
        s3_uri = await timeline.save_postmortem_to_s3(doc)
        return {"s3_uri": s3_uri, "markdown": doc.to_markdown()}

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
        payload = task.get("payload") or {}
        params: dict[str, Any] = (
            {**payload, **(task.get("extracted_params") or {}), **(task.get("params") or {})}
            if isinstance(payload, dict)
            else dict(task.get("params") or {})
        )
        self._params = params
        self._approval_granted = bool(
            params.get("approval_granted") or task.get("approval_granted", False)
        )
        self._services = list(params.get("services") or params.get("affected_services") or [])

        intent_type = task.get("intent_type", "") or params.get("intent_type", "")
        incident_id = str(
            params.get("incident_id") or task.get("task_id") or f"inc-{uuid.uuid4().hex[:8]}"
        )
        self._timeline = IncidentTimeline(incident_id=incident_id)
        self._timeline.add_event("started", task.get("intent", "incident triage"))

        if intent_type in {"incident_postmortem", "draft_postmortem"}:
            result = await self.draft_postmortem(incident_id)
            return {"status": "completed", "agent": "incident", **result}

        user_message = task.get("intent", "Investigate the incident")
        summary, tool_trace = await run_tool_loop(
            self._client,
            system=SYSTEM_PROMPT,
            user_message=user_message,
            tools=TOOL_DEFINITIONS,
            dispatch=self._dispatch_tool,
            max_iterations=MAX_ITERATIONS,
            agent="incident",
        )
        status = "completed" if summary or not tool_trace else "max_iterations"
        return {
            "status": status,
            "agent": "incident",
            "summary": summary,
            "tool_trace": tool_trace,
            "timeline": [
                {
                    "type": e.event_type,
                    "message": e.message,
                    "timestamp": e.timestamp.isoformat(),
                }
                for e in (self._timeline._events if self._timeline else [])
            ],
        }

    async def _dispatch_tool(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        if name == "list_active_alarms":
            return await self.list_active_alarms()
        if name == "get_recent_logs":
            return await self.get_recent_logs(
                inputs.get("services", []),
                int(inputs.get("time_range_minutes", 60)),
            )
        if name == "get_metric_snapshot":
            return await self.get_metric_snapshot(
                inputs.get("services") or self._services,
            )
        if name == "list_recent_deployments":
            return await self.list_recent_deployments(int(inputs.get("hours", 4)))
        if name == "lookup_runbook":
            keywords = inputs.get("symptom_keywords") or inputs.get("symptoms") or []
            return await self.lookup_runbook(keywords)
        if name == "execute_runbook_step":
            step = inputs.get("step") or {}
            if step.get("action") in DESTRUCTIVE_RUNBOOK_ACTIONS and not self._approval_granted:
                return {
                    "requires_approval": True,
                    "action": step.get("action"),
                    "message": "Destructive remediation requires human approval",
                }
            return await self.execute_runbook_step(step)
        if name == "create_pagerduty_incident":
            return await self.create_pagerduty_incident(
                inputs["title"],
                inputs["severity"],
                inputs["body"],
            )
        if name == "create_war_room":
            return await self.create_war_room(
                inputs.get("summary", ""),
                incident_title=inputs.get("incident_title"),
            )
        if name == "draft_postmortem":
            return await self.draft_postmortem(
                str(inputs.get("incident_id") or (self._timeline.incident_id if self._timeline else "")),
            )
        return {"error": f"unknown tool: {name}"}
