"""FastAPI application factory for DevOps Agent."""

import hmac
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import BackgroundTasks, Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from agents.cicd.agent import DeploymentTracker
from db.models import AgentType, Task, TaskStatus
from db.repository import AuditRepository, TaskRepository
from db.session import get_db, get_session_factory
from observability.metrics import (
    AGENT_LATENCY_SECONDS,
    TASKS_COMPLETED,
    metrics_content_type,
    render_metrics,
)
from observability.telemetry import setup_telemetry
from orchestrator.llm import validate_llm_config
from orchestrator.chat import ChatResult, process_user_message
from orchestrator.memory import SessionMemory
from interfaces.api.verify import (
    parse_sns_body,
    verify_github_signature,
    verify_sns_signature,
)

logger = structlog.get_logger(__name__)

limiter = Limiter(key_func=get_remote_address)

INCIDENT_CHANNEL_PREFIX = "devops-agent:incident:"


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class ChatRequest(BaseModel):
    message: str
    session_id: str
    user_id: str


class ChatResponse(BaseModel):
    response: str
    task_id: uuid.UUID
    requires_approval: bool


class TaskSummary(BaseModel):
    id: uuid.UUID
    agent_type: AgentType
    status: TaskStatus
    intent: str
    user_id: str
    channel_id: str
    created_at: str
    updated_at: str


class TaskListResponse(BaseModel):
    items: list[TaskSummary]
    limit: int
    offset: int


class AuditEntry(BaseModel):
    id: uuid.UUID
    action: str
    actor: str
    timestamp: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class TaskDetailResponse(BaseModel):
    task: TaskSummary
    audit_trail: list[AuditEntry]


class HealthResponse(BaseModel):
    status: str
    database: str = "unknown"
    redis: str = "unknown"


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "http_request",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response


class APIKeyMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        if request.url.path.startswith("/api/"):
            expected = os.environ.get("API_KEY", "").strip()
            if expected:
                provided = request.headers.get("X-Api-Key", "")
                if not provided or not _api_key_valid(provided, expected):
                    return Response(
                        content='{"detail":"Unauthorized"}',
                        status_code=401,
                        media_type="application/json",
                    )
        return await call_next(request)


def _api_key_valid(provided: str, expected: str) -> bool:
    return hmac.compare_digest(provided, expected)


# ---------------------------------------------------------------------------
# Background handlers
# ---------------------------------------------------------------------------


async def _process_cloudwatch_alarm(alarm: dict[str, Any]) -> None:
    from agents.incident.agent import IncidentAgent

    alarm_name = alarm.get("AlarmName", "unknown")
    new_state = alarm.get("NewStateValue", "")
    state_change_time = alarm.get("StateChangeTime", "")

    agent = IncidentAgent()
    factory = get_session_factory()

    async with factory() as session:
        task_repo = TaskRepository(session)
        if new_state == "ALARM":
            task = await task_repo.create(
                agent_type=AgentType.INCIDENT,
                intent="incident_triage",
                payload={
                    "source": "cloudwatch",
                    "alarm_name": alarm_name,
                    "state_change_time": state_change_time,
                    "alarm": alarm,
                },
                user_id="cloudwatch",
                channel_id=os.environ.get("OPS_SLACK_CHANNEL", "cloudwatch"),
                status=TaskStatus.RUNNING,
            )
            start = time.perf_counter()
            output = await agent.run(
                {
                    "intent_type": "incident_triage",
                    "payload": task.payload,
                    "extracted_params": {"alarm_name": alarm_name},
                }
            )
            AGENT_LATENCY_SECONDS.labels(agent_type="incident").observe(
                time.perf_counter() - start
            )
            await task_repo.update_result(
                task, result=output, status=TaskStatus.COMPLETED
            )
            TASKS_COMPLETED.labels(agent_type="incident", status="completed").inc()
            await session.commit()
            logger.info("cloudwatch_alarm_handled", alarm_name=alarm_name, task_id=str(task.id))
        elif new_state == "OK":
            task = await task_repo.create(
                agent_type=AgentType.INCIDENT,
                intent="incident_resolve",
                payload={
                    "source": "cloudwatch",
                    "alarm_name": alarm_name,
                    "state_change_time": state_change_time,
                    "alarm": alarm,
                    "action": "resolve",
                },
                user_id="cloudwatch",
                channel_id=os.environ.get("OPS_SLACK_CHANNEL", "cloudwatch"),
            )
            output = await agent.run(
                {
                    "intent_type": "incident_triage",
                    "payload": task.payload,
                    "extracted_params": {"alarm_name": alarm_name, "resolved": True},
                }
            )
            await task_repo.update_result(
                task, result=output, status=TaskStatus.COMPLETED
            )
            TASKS_COMPLETED.labels(agent_type="incident", status="resolved").inc()
            await session.commit()
            logger.info("cloudwatch_alarm_resolved", alarm_name=alarm_name, task_id=str(task.id))


async def _process_github_workflow(payload: dict[str, Any]) -> None:
    await DeploymentTracker.on_workflow_webhook(payload)


async def _process_github_push(payload: dict[str, Any]) -> None:
    auto_ci = os.environ.get("GITHUB_AUTO_CI", "").strip().lower()
    if auto_ci not in ("1", "true", "yes"):
        logger.debug("github_push_ci_skipped", reason="GITHUB_AUTO_CI not enabled")
        return

    ref = payload.get("ref", "")
    repository = payload.get("repository") or {}
    full_name = repository.get("full_name", "")
    default_branch = repository.get("default_branch", "main")
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref

    if branch != default_branch:
        logger.debug("github_push_ci_skipped", branch=branch, default=default_branch)
        return

    workflow_file = os.environ.get("GITHUB_CI_WORKFLOW", "ci.yml")
    logger.info(
        "github_push_ci_trigger",
        repository=full_name,
        branch=branch,
        workflow=workflow_file,
    )
  # Actual dispatch left to tools.github when GITHUB_TOKEN is configured


async def _process_pagerduty_event(event: dict[str, Any]) -> None:
    import tools.slack as slack_tools
    from redis.asyncio import Redis

    event_type = event.get("event", "")
    incident = event.get("incident") or event.get("data", {}).get("incident") or {}
    incident_id = str(incident.get("id", incident.get("incident_id", "")))
    title = incident.get("title", "PagerDuty incident")
    status = incident.get("status", "")

    channel: str | None = None
    redis_url = os.environ.get("REDIS_URL", "").strip()
    if redis_url and incident_id:
        redis = Redis.from_url(redis_url, decode_responses=True)
        try:
            channel = await redis.get(f"{INCIDENT_CHANNEL_PREFIX}{incident_id}:channel")
        finally:
            await redis.aclose()

    if not channel:
        channel = (
            os.environ.get("SLACK_WAR_ROOM_CHANNEL", "").strip()
            or os.environ.get("OPS_SLACK_CHANNEL", "").strip()
        )

    if not channel:
        logger.warning("pagerduty_slack_channel_missing", incident_id=incident_id)
        return

    emoji = {"incident.trigger": ":rotating_light:", "incident.acknowledge": ":eyes:"}.get(
        event_type, ":white_check_mark:"
    )
    text = f"{emoji} *PagerDuty* `{event_type}` — {title}"
    if status:
        text += f" (status: {status})"
    if incident_id:
        text += f"\nIncident: `{incident_id}`"

    try:
        await slack_tools.send_message(channel, text)
    except Exception:
        logger.exception("pagerduty_slack_notify_failed", channel=channel)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def _task_summary(task: Task) -> TaskSummary:
    return TaskSummary(
        id=task.id,
        agent_type=task.agent_type,
        status=task.status,
        intent=task.intent,
        user_id=task.user_id,
        channel_id=task.channel_id,
        created_at=task.created_at.isoformat(),
        updated_at=task.updated_at.isoformat(),
    )


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    setup_telemetry("devops-agent-api")
    validate_llm_config()
    yield


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""
    app = FastAPI(
        title="DevOps Agent",
        description="Multi-agent DevOps orchestration API",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    dashboard_origin = os.environ.get("DASHBOARD_ORIGIN", "").strip()
    if dashboard_origin:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[dashboard_origin],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    app.add_middleware(APIKeyMiddleware)
    app.add_middleware(RequestLoggingMiddleware)

    # -----------------------------------------------------------------------
    # Webhooks (no API key)
    # -----------------------------------------------------------------------

    @app.post("/webhooks/cloudwatch")
    async def cloudwatch_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> dict[str, str]:
        raw = await request.body()
        message = parse_sns_body(raw)

        if not verify_sns_signature(message):
            raise HTTPException(status_code=403, detail="Invalid SNS signature")

        msg_type = message.get("Type", "")
        if msg_type == "SubscriptionConfirmation":
            subscribe_url = message.get("SubscribeURL", "")
            logger.info("sns_subscription_confirmation", url=subscribe_url)
            return {"status": "subscription_confirmation_received"}

        if msg_type != "Notification":
            return {"status": "ignored"}

        inner = message.get("Message", "")
        try:
            alarm = json.loads(inner) if isinstance(inner, str) else inner
        except json.JSONDecodeError:
            alarm = {"raw": inner}

        if isinstance(alarm, dict):
            background_tasks.add_task(_process_cloudwatch_alarm, alarm)

        return {"status": "accepted"}

    @app.post("/webhooks/github")
    async def github_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> dict[str, str]:
        raw = await request.body()
        if not verify_github_signature(raw, request.headers.get("X-Hub-Signature-256")):
            raise HTTPException(status_code=403, detail="Invalid GitHub signature")

        event = request.headers.get("X-GitHub-Event", "")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON") from exc

        if event == "workflow_run":
            background_tasks.add_task(_process_github_workflow, payload)
        elif event == "push":
            background_tasks.add_task(_process_github_push, payload)

        return {"status": "accepted"}

    @app.post("/webhooks/pagerduty")
    async def pagerduty_webhook(
        request: Request,
        background_tasks: BackgroundTasks,
    ) -> dict[str, str]:
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON") from exc

        messages = payload if isinstance(payload, list) else [payload]
        for event in messages:
            event_type = event.get("event", "")
            if event_type in (
                "incident.trigger",
                "incident.acknowledge",
                "incident.resolve",
            ):
                background_tasks.add_task(_process_pagerduty_event, event)

        return {"status": "accepted"}

    # -----------------------------------------------------------------------
    # API routes (API key required when API_KEY is set)
    # -----------------------------------------------------------------------

    @app.get("/api/health", response_model=HealthResponse)
    @limiter.limit("60/minute")
    async def api_health(request: Request) -> HealthResponse:
        db_status = "ok"
        redis_status = "ok"

        if os.environ.get("DATABASE_URL"):
            try:
                from sqlalchemy import text

                factory = get_session_factory()
                async with factory() as session:
                    await session.execute(text("SELECT 1"))
            except Exception as exc:
                db_status = f"error: {exc}"
        else:
            db_status = "skipped"

        if os.environ.get("REDIS_URL"):
            try:
                from redis.asyncio import Redis

                redis = Redis.from_url(os.environ["REDIS_URL"])
                try:
                    await redis.ping()
                finally:
                    await redis.aclose()
            except Exception as exc:
                redis_status = f"error: {exc}"
        else:
            redis_status = "skipped"

        overall = (
            "ok"
            if db_status in ("ok", "skipped") and redis_status in ("ok", "skipped")
            else "degraded"
        )
        return HealthResponse(status=overall, database=db_status, redis=redis_status)

    @app.get("/api/metrics")
    @limiter.limit("60/minute")
    async def api_metrics(request: Request) -> Response:
        return Response(
            content=render_metrics(),
            media_type=metrics_content_type(),
        )

    @app.get("/api/tasks", response_model=TaskListResponse)
    @limiter.limit("60/minute")
    async def list_tasks(
        request: Request,
        limit: int = 50,
        offset: int = 0,
        agent_type: AgentType | None = None,
        session: AsyncSession = Depends(get_db),
    ) -> TaskListResponse:
        repo = TaskRepository(session)
        tasks = await repo.list_recent(limit=limit, offset=offset, agent_type=agent_type)
        return TaskListResponse(
            items=[_task_summary(t) for t in tasks],
            limit=limit,
            offset=offset,
        )

    @app.get("/api/tasks/{task_id}", response_model=TaskDetailResponse)
    @limiter.limit("60/minute")
    async def get_task(
        request: Request,
        task_id: str,
        session: AsyncSession = Depends(get_db),
    ) -> TaskDetailResponse:
        try:
            task_uuid = uuid.UUID(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid task_id") from exc
        task_repo = TaskRepository(session)
        audit_repo = AuditRepository(session)

        task = await task_repo.get_by_id(task_uuid)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")

        audit_logs = await audit_repo.list_by_task(task_uuid)
        return TaskDetailResponse(
            task=_task_summary(task),
            audit_trail=[
                AuditEntry(
                    id=log.id,
                    action=log.action,
                    actor=log.actor,
                    timestamp=log.timestamp.isoformat(),
                    metadata=dict(log.metadata_ or {}),
                )
                for log in audit_logs
            ],
        )

    @app.post("/api/chat", response_model=ChatResponse)
    @limiter.limit("60/minute")
    async def api_chat(
        request: Request,
        chat: ChatRequest,
        session: AsyncSession = Depends(get_db),
    ) -> ChatResponse:
        memory = SessionMemory()
        try:
            result: ChatResult = await process_user_message(
                message=chat.message,
                session_id=chat.session_id,
                user_id=chat.user_id,
                db_session=session,
                memory=memory,
            )
            return ChatResponse(
                response=result.response,
                task_id=result.task_id,
                requires_approval=result.requires_approval,
            )
        finally:
            await memory.close()

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run(
        "interfaces.api.main:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8000")),
        reload=os.environ.get("ENVIRONMENT", "development") == "development",
    )
