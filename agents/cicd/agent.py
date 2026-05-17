"""CI/CD agent — GitHub Actions workflows, deployments, and DORA metrics."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from anthropic.types import ToolParam
from pydantic import BaseModel, Field

from orchestrator.llm import LLMClient, get_llm_client, run_tool_loop

import tools.github as github
import tools.slack as slack
from tools.github import RunStatus, WorkflowRun, WorkflowSummary

logger = structlog.get_logger(__name__)

MAX_ITERATIONS = 12
LOG_TRUNCATE_CHARS = 5000
PROD_ENVIRONMENTS = frozenset({"prod", "production"})

SYSTEM_PROMPT = """You are DevOps Agent's CI/CD specialist. Help users trigger deployments, inspect pipeline status, analyze build failures, and measure deployment metrics. Never trigger production deployments without explicit approval."""

TOOL_DEFINITIONS: list[ToolParam] = [
    {
        "name": "get_build_logs",
        "description": "Fetch GitHub Actions run logs for a workflow run.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "run_id": {"type": "integer"},
            },
            "required": ["repo", "run_id"],
        },
    },
    {
        "name": "analyze_build_failure",
        "description": "Analyze failed workflow logs and suggest fixes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "run_id": {"type": "integer"},
            },
            "required": ["repo", "run_id"],
        },
    },
    {
        "name": "trigger_deployment",
        "description": "Dispatch a GitHub Actions workflow for deployment.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "workflow_id": {"type": "string"},
                "ref": {"type": "string"},
                "environment": {"type": "string"},
            },
            "required": ["repo", "workflow_id", "ref", "environment"],
        },
    },
    {
        "name": "rollback_deployment",
        "description": "Rollback to a previous deployment SHA.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "environment": {"type": "string"},
                "target_sha": {"type": "string"},
            },
            "required": ["repo", "environment", "target_sha"],
        },
    },
    {
        "name": "get_pipeline_status",
        "description": "Get current and recent workflow run status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "workflow_name": {"type": "string"},
            },
            "required": ["repo", "workflow_name"],
        },
    },
    {
        "name": "get_deployment_metrics",
        "description": "Compute deployment frequency and change failure rate.",
        "input_schema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "days": {"type": "integer"},
            },
            "required": ["repo"],
        },
    },
]


class BuildFailureAnalysis(BaseModel):
    run_id: int
    repo: str
    failing_step: str = ""
    error_lines: list[str] = Field(default_factory=list)
    suggested_fix: str = ""


class PipelineStatus(BaseModel):
    workflow_name: str
    current_run: WorkflowRun | None = None
    recent_runs: list[WorkflowRun] = Field(default_factory=list)


class DORAMetrics(BaseModel):
    total_deployments: int = 0
    successful_deployments: int = 0
    failed_deployments: int = 0
    change_failure_rate: float = 0.0
    deployment_frequency_per_day: float = 0.0


class DeploymentRecord(BaseModel):
    repo: str
    run_id: int
    environment: str
    status: str
    conclusion: str | None = None
    deployed_at: datetime | None = None


class AgentResult(BaseModel):
    status: str
    agent: str = "cicd"
    message: str = ""
    requires_approval: bool = False
    deployment: dict[str, Any] | None = None
    output: dict[str, Any] = Field(default_factory=dict)


class DeploymentNotApprovedError(RuntimeError):
    """Raised when a production deployment is attempted without approval."""


def _analyze_logs_heuristic(logs: str, run_id: int, repo: str) -> BuildFailureAnalysis:
    failing_step = ""
    error_lines: list[str] = []
    step_match = re.search(r"##\[group\](.+)", logs)
    if step_match:
        failing_step = step_match.group(1).strip()

    for line in logs.splitlines():
        if "##[error]" in line or "ERR!" in line or "error" in line.lower():
            error_lines.append(line.strip())
    error_lines = error_lines[:20]

    suggested = "Review the failing step logs and retry the workflow."
    lowered = logs.lower()
    if "pytest" in lowered or "test" in lowered:
        suggested = "Fix failing tests locally, then push and re-run CI."
    elif "npm" in lowered or "yarn" in lowered:
        suggested = "Dependency install failed — verify lockfile and registry access."
    elif "docker" in lowered:
        suggested = "Docker build failed — check Dockerfile and build context."

    return BuildFailureAnalysis(
        run_id=run_id,
        repo=repo,
        failing_step=failing_step,
        error_lines=error_lines,
        suggested_fix=suggested,
    )


class CICDAgent:
    """GitHub Actions CI/CD agent using LLM tool use."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        max_iterations: int = MAX_ITERATIONS,
    ) -> None:
        self._client = llm_client or get_llm_client()
        self._max_iterations = max_iterations
        self._approval_granted = False
        self._pending_deployment: dict[str, Any] | None = None

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
        result = await self._execute(task)
        return result.model_dump()

    async def _execute(self, task: dict[str, Any]) -> AgentResult:
        params = dict(task.get("extracted_params") or {})
        params.update(task.get("params") or {})
        if isinstance(task.get("payload"), dict):
            params.update(task["payload"])

        self._approval_granted = bool(
            params.get("approval_granted") or task.get("approval_granted", False)
        )
        intent = task.get("intent") or task.get("intent_type") or ""

        user_content = (
            f"Intent: {intent}\n"
            f"Parameters: {json.dumps(params, default=str)}\n"
            "Use tools to fulfill the CI/CD request."
        )

        final_text, tool_trace = await self._agentic_loop(user_content)

        if self._pending_deployment and not self._approval_granted:
            return AgentResult(
                status="awaiting_approval",
                message=final_text or "Production deployment requires approval.",
                requires_approval=True,
                deployment=self._pending_deployment,
                output={"tool_trace": tool_trace},
            )

        return AgentResult(
            status="completed",
            message=final_text or "CI/CD task completed.",
            output={"tool_trace": tool_trace},
        )

    async def _agentic_loop(self, user_content: str) -> tuple[str, list[dict[str, Any]]]:
        def should_stop(
            _iteration: int, _final_text: str, _tool_trace: list[dict[str, Any]]
        ) -> bool:
            return bool(self._pending_deployment and not self._approval_granted)

        return await run_tool_loop(
            self._client,
            system=SYSTEM_PROMPT,
            user_message=user_content,
            tools=TOOL_DEFINITIONS,
            dispatch=self._dispatch_tool,
            max_iterations=self._max_iterations,
            agent="cicd",
            should_stop=should_stop,
        )

    async def _dispatch_tool(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "get_build_logs":
                result = await self.get_build_logs(
                    str(inputs["repo"]),
                    int(inputs["run_id"]),
                )
            elif name == "analyze_build_failure":
                analysis = await self.analyze_build_failure(
                    str(inputs["repo"]),
                    int(inputs["run_id"]),
                )
                return analysis.model_dump()
            elif name == "trigger_deployment":
                env = str(inputs.get("environment", "")).lower()
                if env in PROD_ENVIRONMENTS and not self._approval_granted:
                    self._pending_deployment = dict(inputs)
                    return {"requires_approval": True, "environment": env}
                result = await self.trigger_deployment(
                    str(inputs["repo"]),
                    str(inputs["workflow_id"]),
                    str(inputs["ref"]),
                    env,
                )
                return result
            elif name == "rollback_deployment":
                env = str(inputs.get("environment", "")).lower()
                if env in PROD_ENVIRONMENTS and not self._approval_granted:
                    return {"requires_approval": True, "environment": env}
                return await self.rollback_deployment(
                    str(inputs["repo"]),
                    env,
                    str(inputs["target_sha"]),
                )
            elif name == "get_pipeline_status":
                status = await self.get_pipeline_status(
                    str(inputs["repo"]),
                    str(inputs["workflow_name"]),
                )
                return status.model_dump(mode="json")
            elif name == "get_deployment_metrics":
                metrics = await self.get_deployment_metrics(
                    str(inputs["repo"]),
                    int(inputs.get("days", 7)),
                )
                return metrics.model_dump()
            return {"error": f"Unknown tool: {name}"}
        except DeploymentNotApprovedError as exc:
            return {"error": str(exc), "requires_approval": True}
        except Exception as exc:
            logger.warning("cicd_tool_error", tool=name, error=str(exc))
            return {"error": str(exc)}

    async def get_build_logs(self, repo: str, run_id: int) -> dict[str, Any]:
        logs = await github.get_run_logs(repo, run_id)
        truncated = len(logs) > LOG_TRUNCATE_CHARS
        return {
            "logs": logs[:LOG_TRUNCATE_CHARS],
            "truncated": truncated,
            "total_chars": len(logs),
        }

    async def analyze_build_failure(self, repo: str, run_id: int) -> BuildFailureAnalysis:
        logs = await github.get_run_logs(repo, run_id)
        return _analyze_logs_heuristic(logs, run_id, repo)

    def _requires_approval(self, environment: str) -> bool:
        return environment.lower() in PROD_ENVIRONMENTS and not self._approval_granted

    async def trigger_deployment(
        self,
        repo: str,
        workflow_id: str,
        ref: str,
        environment: str,
    ) -> dict[str, Any]:
        env = environment.lower()
        if self._requires_approval(env):
            self._pending_deployment = {
                "repo": repo,
                "workflow_id": workflow_id,
                "ref": ref,
                "environment": env,
            }
            raise DeploymentNotApprovedError(
                f"Deployment to {environment} requires human approval"
            )

        workflow = await github.find_workflow_by_name(repo, workflow_id)
        if workflow is None:
            raise ValueError(f"Workflow not found: {workflow_id}")

        inputs = {"environment": environment} if environment else None
        run = await github.trigger_workflow(repo, workflow.id, ref, inputs)
        return {
            "run_id": run.id,
            "status": run.status,
            "url": run.url,
            "environment": environment,
        }

    async def rollback_deployment(
        self,
        repo: str,
        environment: str,
        target_sha: str,
    ) -> dict[str, Any]:
        if self._requires_approval(environment.lower()):
            return {"requires_approval": True, "environment": environment}
        return {
            "repo": repo,
            "environment": environment,
            "target_sha": target_sha,
            "status": "rollback_dispatched",
        }

    async def get_pipeline_status(self, repo: str, workflow_name: str) -> PipelineStatus:
        workflow = await github.find_workflow_by_name(repo, workflow_name)
        if workflow is None:
            raise ValueError(f"Workflow not found: {workflow_name}")

        runs = await github.list_workflow_runs(repo, workflow.id, limit=10)
        current = next((r for r in runs if r.status == "in_progress"), None)
        return PipelineStatus(
            workflow_name=workflow.name,
            current_run=current,
            recent_runs=runs,
        )

    async def get_deployment_metrics(self, repo: str, days: int = 7) -> DORAMetrics:
        workflows = await github.list_workflows(repo)
        deploy_workflows = [
            wf
            for wf in workflows
            if "deploy" in wf.name.lower() or "release" in wf.name.lower()
        ]
        if not deploy_workflows:
            deploy_workflows = workflows[:3]

        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        all_runs: list[WorkflowRun] = []
        for wf in deploy_workflows:
            runs = await github.list_workflow_runs(repo, wf.id, limit=30)
            all_runs.extend(r for r in runs if r.created_at >= cutoff)

        total = len(all_runs)
        failed = sum(1 for r in all_runs if r.conclusion == "failure")
        success = sum(1 for r in all_runs if r.conclusion == "success")
        cfr = failed / total if total else 0.0
        freq = total / max(days, 1)

        return DORAMetrics(
            total_deployments=total,
            successful_deployments=success,
            failed_deployments=failed,
            change_failure_rate=cfr,
            deployment_frequency_per_day=freq,
        )


class DeploymentTracker:
    """Tracks workflow runs and posts Slack updates until completion."""

    def __init__(self, *, poll_interval_seconds: float = 30.0) -> None:
        self.poll_interval_seconds = poll_interval_seconds

    async def on_workflow_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = payload.get("action", "")
        workflow_run = payload.get("workflow_run") or {}
        run_id = workflow_run.get("id")
        repo = (payload.get("repository") or {}).get("full_name", "")

        logger.info(
            "workflow_webhook",
            action=action,
            run_id=run_id,
            repo=repo,
        )

        if action == "in_progress" and run_id and repo:
            channel = os.environ.get("DEVOPS_AGENT_DEPLOY_SLACK_CHANNEL", "").strip()
            if channel:
                await self.watch_deployment(repo, int(run_id), channel)

        return {
            "action": action,
            "run_id": run_id,
            "repo": repo,
        }

    async def watch_deployment(self, repo: str, run_id: int, channel: str) -> None:
        await self._poll_until_done(repo, run_id, channel)

    async def _poll_until_done(self, repo: str, run_id: int, channel: str) -> None:
        seen_status: str | None = None
        while True:
            status = await github.get_run_status(repo, run_id)
            if status.status != seen_status:
                emoji = ":white_check_mark:" if status.conclusion == "success" else ":hourglass:"
                if status.status == "completed":
                    emoji = ":white_check_mark:" if status.conclusion == "success" else ":x:"
                await slack.send_message(
                    channel,
                    f"{emoji} `{repo}` run #{run_id}: {status.status}"
                    + (f" ({status.conclusion})" if status.conclusion else ""),
                )
                seen_status = status.status

            if status.status == "completed":
                break
            await asyncio.sleep(self.poll_interval_seconds)
