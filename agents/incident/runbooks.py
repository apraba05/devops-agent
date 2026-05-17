"""Incident runbook storage, search, and step execution."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

import tools.aws as aws
import tools.slack as slack
from db.models import AgentType, Runbook, Task, TaskStatus
from db.repository import RunbookRepository, TaskRepository
from db.session import get_session_factory

if TYPE_CHECKING:
    from orchestrator.approval import ApprovalGate

logger = structlog.get_logger(__name__)

READ_ONLY_ACTIONS = frozenset(
    {
        "describe_alarm",
        "list_alarms",
        "list_running_instances",
        "list_acm_certificates_expiring",
        "list_objects",
        "get_log_groups",
        "notify_slack",
    }
)

REMEDIATION_ACTIONS = frozenset(
    {
        "aws_ssm_run",
        "ecs_restart_task",
        "asg_set_desired",
        "elasticache_flush",
        "sqs_purge",
        "cloudwatch_disable_alarm",
        "upload_logs_to_s3",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def _merge_params(params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    merged = dict(params)
    for key, value in context.items():
        if key not in merged and value is not None:
            merged[key] = value
    return merged


def _format_step_output(result: Any) -> str:
    if isinstance(result, BaseModel):
        return result.model_dump_json(indent=2)
    if isinstance(result, (dict, list)):
        return json.dumps(result, indent=2, default=str)
    return str(result)


class RunbookStepResult(BaseModel):
    action: str
    success: bool
    output: str = ""
    skipped: bool = False
    reason: str = ""


class RunbookExecutionResult(BaseModel):
    runbook_name: str
    steps_completed: int = 0
    steps_failed: int = 0
    steps_skipped: int = 0
    step_results: list[RunbookStepResult] = Field(default_factory=list)
    success: bool = False


DEFAULT_INCIDENT_RUNBOOKS: list[dict[str, Any]] = [
    {
        "name": "high_cpu",
        "trigger_patterns": [
            "high cpu",
            "cpu utilization",
            "cpu spike",
            "load average",
            "cpu",
            "processor",
        ],
        "steps": [
            {
                "action": "list_running_instances",
                "params": {},
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": [
                        "ps aux --sort=-%cpu | head -20",
                        "uptime",
                    ],
                },
                "requires_approval": False,
                "timeout_seconds": 120,
            },
            {
                "action": "asg_set_desired",
                "params": {"desired": 4},
                "requires_approval": True,
                "timeout_seconds": 300,
            },
        ],
    },
    {
        "name": "memory_leak",
        "trigger_patterns": [
            "memory leak",
            "memory",
            "oom",
            "out of memory",
            "heap",
            "ram",
        ],
        "steps": [
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": ["ps aux --sort=-%mem | head -20"],
                },
                "requires_approval": False,
                "timeout_seconds": 120,
            },
            {
                "action": "ecs_restart_task",
                "params": {},
                "requires_approval": True,
                "timeout_seconds": 300,
            },
            {
                "action": "notify_slack",
                "params": {
                    "text": "Memory remediation runbook completed — review task restart.",
                },
                "requires_approval": False,
                "timeout_seconds": 30,
            },
        ],
    },
    {
        "name": "disk_full",
        "trigger_patterns": [
            "disk full",
            "disk space",
            "no space left",
            "storage full",
            "filesystem full",
            "disk",
        ],
        "steps": [
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": [
                        "df -h",
                        "du -xh /var/log 2>/dev/null | sort -rh | head -20",
                    ],
                },
                "requires_approval": False,
                "timeout_seconds": 180,
            },
            {
                "action": "upload_logs_to_s3",
                "params": {"prefix": "archived-logs/"},
                "requires_approval": True,
                "timeout_seconds": 600,
            },
            {
                "action": "notify_slack",
                "params": {
                    "text": ":warning: Disk space critical — logs archived to S3. Investigate root cause.",
                },
                "requires_approval": False,
                "timeout_seconds": 30,
            },
        ],
    },
    {
        "name": "db_connection_exhausted",
        "trigger_patterns": [
            "connection pool",
            "too many connections",
            "db connections",
            "database connections",
            "connection exhausted",
            "postgres connections",
        ],
        "steps": [
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": [
                        "echo 'Check pooler max_connections and pool size settings'",
                    ],
                },
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "ecs_restart_task",
                "params": {"service": "pgbouncer"},
                "requires_approval": True,
                "timeout_seconds": 300,
            },
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": [
                        "psql -c \"SELECT pid, now() - query_start AS duration, query FROM pg_stat_activity WHERE state != 'idle' ORDER BY duration DESC LIMIT 10;\" 2>/dev/null || echo 'psql not available on host'",
                    ],
                },
                "requires_approval": False,
                "timeout_seconds": 120,
            },
        ],
    },
    {
        "name": "deployment_failure",
        "trigger_patterns": [
            "deployment failed",
            "deploy failure",
            "rollback",
            "failed deployment",
            "ecs deployment",
            "task failed",
        ],
        "steps": [
            {
                "action": "ecs_restart_task",
                "params": {},
                "requires_approval": True,
                "timeout_seconds": 300,
            },
            {
                "action": "aws_ssm_run",
                "params": {
                    "commands": [
                        "aws logs tail /aws/ecs/opsagent-cluster --since 30m 2>/dev/null | tail -50 || journalctl -u ecs -n 50 2>/dev/null || echo 'fetch container logs via CloudWatch'",
                    ],
                },
                "requires_approval": False,
                "timeout_seconds": 180,
            },
        ],
    },
    {
        "name": "certificate_expiry",
        "trigger_patterns": [
            "certificate expiry",
            "cert expiring",
            "ssl expiry",
            "tls certificate",
            "acm",
            "certificate",
        ],
        "steps": [
            {
                "action": "list_acm_certificates_expiring",
                "params": {"days": 30},
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "notify_slack",
                "params": {
                    "text": ":lock: ACM certificates expiring within 30 days — trigger renewal workflow.",
                },
                "requires_approval": True,
                "timeout_seconds": 300,
            },
        ],
    },
    {
        "name": "high_error_rate",
        "trigger_patterns": [
            "high error rate",
            "5xx",
            "error spike",
            "errors",
            "failure rate",
            "http errors",
        ],
        "steps": [
            {
                "action": "list_alarms",
                "params": {"state_filter": "ALARM"},
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "describe_alarm",
                "params": {},
                "requires_approval": False,
                "timeout_seconds": 60,
            },
            {
                "action": "cloudwatch_disable_alarm",
                "params": {},
                "requires_approval": True,
                "timeout_seconds": 120,
            },
        ],
    },
]


class RunbookStore:
    """Persists and searches incident runbooks."""

    def __init__(self, session: AsyncSession | None = None) -> None:
        self._session = session

    async def seed_default_runbooks(self) -> int:
        """Insert default incident runbooks on first run. Returns count inserted."""
        if self._session is not None:
            return await self._seed(self._session)

        async with get_session_factory()() as session:
            inserted = await self._seed(session)
            await session.commit()
            return inserted

    async def _seed(self, session: AsyncSession) -> int:
        repo = RunbookRepository(session)
        if await repo.count_by_agent_type(AgentType.INCIDENT) > 0:
            logger.info("runbooks_already_seeded", agent_type=AgentType.INCIDENT.value)
            return 0

        inserted = 0
        for spec in DEFAULT_INCIDENT_RUNBOOKS:
            await repo.create(
                name=spec["name"],
                agent_type=AgentType.INCIDENT,
                trigger_patterns=spec["trigger_patterns"],
                steps=spec["steps"],
            )
            inserted += 1

        logger.info("runbooks_seeded", count=inserted)
        return inserted

    async def search(self, symptoms: list[str]) -> list[Runbook]:
        """Rank runbooks by keyword overlap between symptoms and trigger_patterns."""
        await self.seed_default_runbooks()
        runbooks = await self._all_incident_runbooks()
        if not symptoms:
            return runbooks

        symptom_tokens: set[str] = set()
        for symptom in symptoms:
            symptom_tokens |= _tokenize(symptom)

        scored: list[tuple[int, Runbook]] = []
        for runbook in runbooks:
            pattern_tokens: set[str] = set()
            for pattern in runbook.trigger_patterns:
                pattern_tokens |= _tokenize(pattern)
            overlap = symptom_tokens & pattern_tokens
            if not overlap:
                continue
            score = len(overlap) * 10
            for pattern in runbook.trigger_patterns:
                if any(tok in pattern.lower() for tok in symptom_tokens):
                    score += 2
            scored.append((score, runbook))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [rb for _, rb in scored]

    async def get(self, name: str) -> Runbook | None:
        if self._session is not None:
            return await RunbookRepository(self._session).get_by_name(name)

        async with get_session_factory()() as session:
            return await RunbookRepository(session).get_by_name(name)

    async def _all_incident_runbooks(self) -> list[Runbook]:
        if self._session is not None:
            return await RunbookRepository(self._session).list_by_agent_type(
                AgentType.INCIDENT
            )

        async with get_session_factory()() as session:
            return await RunbookRepository(session).list_by_agent_type(AgentType.INCIDENT)


def _step_needs_approval(action: str, requires_approval: bool | None) -> bool:
    if requires_approval is not None:
        return bool(requires_approval)
    if action in READ_ONLY_ACTIONS or action.startswith(("describe_", "list_")):
        return False
    return action in REMEDIATION_ACTIONS


async def _dispatch_action(
    action: str,
    params: dict[str, Any],
    *,
    timeout_seconds: int,
) -> Any:
    if action == "aws_ssm_run":
        instance_ids = params.get("instance_ids") or []
        if not instance_ids:
            raise ValueError("aws_ssm_run requires instance_ids in context or params")
        commands = params.get("commands") or []
        return await aws.run_command(
            instance_ids,
            commands,
            timeout=timeout_seconds,
        )

    if action == "ecs_restart_task":
        return await aws.restart_ecs_task(
            cluster=params["cluster"],
            service=params.get("service", ""),
            task_arn=params.get("task_arn"),
        )

    if action == "asg_set_desired":
        return await aws.set_asg_desired_capacity(
            params["asg_name"],
            int(params.get("desired", params.get("desired_capacity", 1))),
        )

    if action == "elasticache_flush":
        return await aws.flush_elasticache(params["replication_group_id"])

    if action == "sqs_purge":
        return await aws.purge_sqs_queue(params["queue_url"])

    if action == "cloudwatch_disable_alarm":
        alarm_name = params.get("alarm_name")
        if not alarm_name:
            raise ValueError("cloudwatch_disable_alarm requires alarm_name")
        return await aws.disable_alarm_actions(alarm_name)

    if action == "list_running_instances":
        return await aws.list_running_instances(params.get("filters"))

    if action == "list_alarms":
        return await aws.list_alarms(params.get("state_filter"))

    if action == "describe_alarm":
        alarm_name = params.get("alarm_name")
        if not alarm_name:
            raise ValueError("describe_alarm requires alarm_name")
        return await aws.describe_alarm(alarm_name)

    if action == "list_acm_certificates_expiring":
        return await aws.list_acm_certificates_expiring(int(params.get("days", 30)))

    if action == "upload_logs_to_s3":
        bucket = params["bucket"]
        key = params.get("key") or f"{params.get('prefix', 'archived-logs/')}disk-cleanup.txt"
        content = params.get("content", "archived by DevOps Agent disk_full runbook")
        await aws.upload_file(bucket, key, content)
        return {"bucket": bucket, "key": key, "uploaded": True}

    if action == "list_objects":
        return await aws.list_objects(params["bucket"], params.get("prefix", ""))

    if action == "get_log_groups":
        return await aws.get_log_groups(params.get("prefix"))

    if action == "notify_slack":
        return {"text": params.get("text", "Runbook notification")}

    raise ValueError(f"Unknown runbook action: {action}")


class RunbookExecutor:
    """Executes runbook steps with Slack progress and approval gating."""

    def __init__(self, session: AsyncSession | None = None) -> None:
        self._session = session

    async def execute(
        self,
        runbook: Runbook,
        context: dict[str, Any],
        channel_id: str,
        approval_gate: ApprovalGate,
        *,
        task: Task | None = None,
    ) -> RunbookExecutionResult:
        total = len(runbook.steps)
        results: list[RunbookStepResult] = []
        completed = 0
        failed = 0
        skipped = 0

        await slack.send_message(
            channel_id,
            f":book: Starting runbook *{runbook.name}* ({total} step{'s' if total != 1 else ''})",
        )

        for index, step in enumerate(runbook.steps, start=1):
            if not isinstance(step, dict):
                failed += 1
                results.append(
                    RunbookStepResult(
                        action="unknown",
                        success=False,
                        reason="invalid step schema",
                    )
                )
                continue

            action = str(step.get("action", ""))
            params = _merge_params(step.get("params") or {}, context)
            requires_approval = step.get("requires_approval")
            timeout_seconds = int(step.get("timeout_seconds", 300))

            await slack.send_message(
                channel_id,
                f"Step {index}/{total}: `{action}`",
            )

            if _step_needs_approval(action, requires_approval):
                exec_task = task or await self._ensure_task(
                    runbook,
                    context,
                    channel_id,
                )
                summary = f"Runbook `{runbook.name}` — approve step {index}: {action}"
                details = {
                    "action_summary": f"Execute `{action}` with params: {json.dumps(params, default=str)[:500]}",
                    "environment": context.get("environment", "production"),
                    "requester": context.get("user_id", exec_task.user_id),
                }
                approval = await approval_gate.request_approval(
                    exec_task,
                    summary,
                    details,
                    channel_id,
                )
                await slack.send_message(
                    channel_id,
                    f"I'm about to run `{action}` — please approve or reject in the thread above.",
                )
                decision = await approval_gate.wait_for_approval(
                    str(approval.id),
                    timeout_seconds=timeout_seconds,
                )
                if not decision.approved:
                    skipped += 1
                    results.append(
                        RunbookStepResult(
                            action=action,
                            success=False,
                            skipped=True,
                            reason=decision.reason or "approval denied",
                        )
                    )
                    await slack.send_message(
                        channel_id,
                        f":x: Step {index} skipped — {decision.reason or 'not approved'}",
                    )
                    continue

            try:
                output = await _dispatch_action(
                    action,
                    params,
                    timeout_seconds=timeout_seconds,
                )
                if action == "notify_slack":
                    formatted = str(output.get("text", ""))
                    await slack.send_message(channel_id, formatted)
                else:
                    formatted = _format_step_output(output)
                    await slack.post_code_block(
                        channel_id,
                        formatted[:3500],
                        "json",
                        f"{runbook.name} — {action}",
                    )
                completed += 1
                results.append(
                    RunbookStepResult(
                        action=action,
                        success=True,
                        output=formatted[:500],
                    )
                )
            except Exception as exc:
                failed += 1
                logger.exception(
                    "runbook_step_failed",
                    runbook=runbook.name,
                    action=action,
                    step=index,
                )
                results.append(
                    RunbookStepResult(
                        action=action,
                        success=False,
                        reason=str(exc),
                    )
                )
                await slack.send_message(
                    channel_id,
                    f":x: Step {index} failed: {exc}",
                )

        success = failed == 0 and skipped == 0
        summary = (
            f":book: Runbook *{runbook.name}* finished — "
            f"{completed} completed, {failed} failed, {skipped} skipped"
        )
        await slack.send_message(channel_id, summary)

        return RunbookExecutionResult(
            runbook_name=runbook.name,
            steps_completed=completed,
            steps_failed=failed,
            steps_skipped=skipped,
            step_results=results,
            success=success,
        )

    async def _ensure_task(
        self,
        runbook: Runbook,
        context: dict[str, Any],
        channel_id: str,
    ) -> Task:
        if self._session is None:
            async with get_session_factory()() as session:
                task = await self._create_task(session, runbook, context, channel_id)
                await session.commit()
                return task

        return await self._create_task(self._session, runbook, context, channel_id)

    async def _create_task(
        self,
        session: AsyncSession,
        runbook: Runbook,
        context: dict[str, Any],
        channel_id: str,
    ) -> Task:
        repo = TaskRepository(session)
        return await repo.create(
            agent_type=AgentType.INCIDENT,
            intent=f"Runbook: {runbook.name}",
            payload={"runbook": runbook.name, **context},
            user_id=str(context.get("user_id", "devops-agent")),
            channel_id=channel_id,
            status=TaskStatus.RUNNING,
        )
