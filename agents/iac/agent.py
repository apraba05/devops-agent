"""DevOps Agent IaC specialist — LLM tool-use loop over Terraform and AWS."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from string import Template
from typing import Any, AsyncIterator

import httpx
import structlog
from anthropic.types import ToolParam
from pydantic import BaseModel, Field

from orchestrator.llm import LLMClient, get_llm_client, run_tool_loop

import tools.aws as aws
import tools.slack as slack
import tools.terraform as terraform
from tools.terraform import (
    ApplyResult,
    DriftResult,
    PlanResult,
    StateResult,
    TerraformWorkspace,
    ValidationResult,
)

logger = structlog.get_logger(__name__)

MAX_ITERATIONS = 15
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

SYSTEM_PROMPT = """You are DevOps Agent's IaC specialist. Generate production-quality Terraform HCL following AWS best practices. Always: use data sources to look up existing resources, tag all resources with Environment/Project/ManagedBy=DevOps Agent, use variables for all configurable values, split into main.tf/variables.tf/outputs.tf. Never apply without a validated plan. Explain each resource you create in plain English."""

TOOL_DEFINITIONS: list[ToolParam] = [
    {
        "name": "generate_terraform",
        "description": "Generate Terraform HCL for a resource type and write files to the workspace.",
        "input_schema": {
            "type": "object",
            "properties": {
                "resource_type": {
                    "type": "string",
                    "description": "Resource template name (vpc, ec2, rds, s3, ecs_service, lambda).",
                },
                "config": {
                    "type": "object",
                    "description": "Key-value config used to fill template placeholders and variables.",
                },
            },
            "required": ["resource_type", "config"],
        },
    },
    {
        "name": "run_terraform_plan",
        "description": "Run terraform plan in the current workspace and return structured changes.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_terraform_validate",
        "description": "Run terraform validate in the current workspace.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "detect_infrastructure_drift",
        "description": "Detect configuration drift via terraform plan -detailed-exitcode.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "estimate_cost",
        "description": "Estimate monthly cost delta from a terraform plan JSON string.",
        "input_schema": {
            "type": "object",
            "properties": {
                "plan_json": {
                    "type": "string",
                    "description": "Terraform plan output in JSON format.",
                }
            },
            "required": ["plan_json"],
        },
    },
    {
        "name": "apply_terraform",
        "description": "Apply the validated Terraform plan. Only available after orchestrator approval.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "read_current_state",
        "description": "Show current Terraform state as structured resources.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_aws_resources",
        "description": "List existing AWS resources to inform data sources and imports.",
        "input_schema": {
            "type": "object",
            "properties": {
                "resource_type": {
                    "type": "string",
                    "description": "AWS resource family (ec2, s3, etc.).",
                },
                "region": {
                    "type": "string",
                    "description": "AWS region (optional; uses default if omitted).",
                },
            },
            "required": ["resource_type"],
        },
    },
]


class PlanSummary(BaseModel):
    """Summary returned to the orchestrator for human approval."""

    adds: int = 0
    changes: int = 0
    destroys: int = 0
    resource_addresses: list[str] = Field(default_factory=list)
    estimated_monthly_cost_delta: float | None = None
    valid: bool = False
    validation_errors: list[str] = Field(default_factory=list)


class AgentResult(BaseModel):
    """Compatible with orchestrator TaskResult.output shape."""

    status: str
    agent: str = "iac"
    message: str = ""
    plan_summary: PlanSummary | None = None
    output: dict[str, Any] = Field(default_factory=dict)


class CostEstimate(BaseModel):
    monthly_cost_delta: float
    currency: str = "USD"
    mock: bool = False
    breakdown: list[dict[str, Any]] = Field(default_factory=list)


class ApplyNotApprovedError(RuntimeError):
    """Raised when apply_terraform is invoked without approval."""


class IaCAgent:
    """Terraform / AWS IaC agent using LLM tool use."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        max_iterations: int = MAX_ITERATIONS,
    ) -> None:
        self._client = llm_client or get_llm_client()
        self._max_iterations = max_iterations
        self._working_dir: str | None = None
        self._approval_granted = False
        self._slack_channel: str | None = None
        self._task_id: str | None = None
        self._last_plan: PlanResult | None = None
        self._last_plan_summary: PlanSummary | None = None

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
        """Execute plan or apply phase; returns a dict for orchestrator/router.py."""
        result = await self._execute(task)
        return result.model_dump()

    async def _execute(self, task: dict[str, Any]) -> AgentResult:
        """Execute plan phase or apply phase based on approval_granted in params."""
        payload = task.get("payload") or {}
        if isinstance(payload, dict):
            params: dict[str, Any] = {
                **payload,
                **(task.get("extracted_params") or {}),
                **(task.get("params") or {}),
            }
        else:
            params = dict(task.get("params") or {})

        intent = (
            task.get("intent")
            or params.get("intent")
            or task.get("intent_type", "")
            or task.get("action", "")
        )
        self._approval_granted = bool(
            params.get("approval_granted") or task.get("approval_granted", False)
        )
        self._slack_channel = (
            params.get("slack_channel") or task.get("channel_id") or payload.get("channel_id")
        )
        self._task_id = str(task.get("task_id") or params.get("task_id") or "")

        working_dir = params.get("working_dir")
        logger.info(
            "iac_agent_run",
            intent=intent,
            approval_granted=self._approval_granted,
            working_dir=working_dir,
        )

        try:
            async with self._workspace(working_dir) as wd:
                self._working_dir = wd
                if self._approval_granted:
                    return await self._run_apply_phase(intent, params)
                return await self._run_plan_phase(intent, params)
        except Exception as exc:
            logger.exception("iac_agent_failed", error=str(exc))
            return AgentResult(
                status="failed",
                message=str(exc),
                output={"error": str(exc)},
            )

    @asynccontextmanager
    async def _workspace(self, working_dir: str | None) -> AsyncIterator[str]:
        if working_dir:
            path = Path(working_dir)
            path.mkdir(parents=True, exist_ok=True)
            yield str(path)
            return

        async with TerraformWorkspace() as path:
            yield path

    async def _run_plan_phase(
        self, intent: str, params: dict[str, Any]
    ) -> AgentResult:
        user_content = self._build_user_message(intent, params, phase="plan")
        final_text, tool_trace = await self._agentic_loop(user_content)

        if self._last_plan_summary and self._last_plan_summary.valid:
            summary = self._last_plan_summary
            return AgentResult(
                status="awaiting_approval",
                message=final_text or "Terraform plan validated; approval required before apply.",
                plan_summary=summary,
                output={
                    "phase": "plan",
                    "plan_summary": summary.model_dump(),
                    "tool_trace": tool_trace,
                },
            )

        return AgentResult(
            status="completed" if self._last_plan_summary else "failed",
            message=final_text or "IaC plan phase finished without a validated plan.",
            plan_summary=self._last_plan_summary,
            output={"phase": "plan", "tool_trace": tool_trace},
        )

    async def _run_apply_phase(
        self, intent: str, params: dict[str, Any]
    ) -> AgentResult:
        user_content = self._build_user_message(intent, params, phase="apply")
        final_text, tool_trace = await self._agentic_loop(
            user_content,
            allow_apply=True,
        )

        if self._slack_channel:
            await self._post_completion_to_slack(final_text, tool_trace)

        return AgentResult(
            status="completed",
            message=final_text or "Terraform apply completed.",
            plan_summary=self._last_plan_summary,
            output={"phase": "apply", "tool_trace": tool_trace},
        )

    def _build_user_message(
        self, intent: str, params: dict[str, Any], *, phase: str
    ) -> str:
        extra = json.dumps({k: v for k, v in params.items() if k != "working_dir"})
        return (
            f"Phase: {phase}\n"
            f"Intent: {intent}\n"
            f"Parameters: {extra}\n"
            f"Working directory: {self._working_dir}\n"
            "Follow DevOps Agent IaC workflow for this phase."
        )

    async def _agentic_loop(
        self,
        user_content: str,
        *,
        allow_apply: bool = False,
    ) -> tuple[str, list[dict[str, Any]]]:
        def should_stop(
            _iteration: int, _final_text: str, _tool_trace: list[dict[str, Any]]
        ) -> bool:
            return (
                not allow_apply
                and self._last_plan_summary is not None
                and self._last_plan_summary.valid
            )

        async def dispatch(name: str, inputs: dict[str, Any]) -> dict[str, Any]:
            return await self._dispatch_tool(name, inputs)

        return await run_tool_loop(
            self._client,
            system=SYSTEM_PROMPT,
            user_message=user_content,
            tools=TOOL_DEFINITIONS,
            dispatch=dispatch,
            max_iterations=self._max_iterations,
            agent="iac",
            allow_apply=allow_apply,
            should_stop=should_stop,
        )

    async def _dispatch_tool(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "generate_terraform": self.generate_terraform,
            "run_terraform_plan": self.run_terraform_plan,
            "run_terraform_validate": self.run_terraform_validate,
            "detect_infrastructure_drift": self.detect_infrastructure_drift,
            "estimate_cost": self.estimate_cost,
            "apply_terraform": self.apply_terraform,
            "read_current_state": self.read_current_state,
            "list_aws_resources": self.list_aws_resources,
        }.get(name)

        if handler is None:
            return {"error": f"Unknown tool: {name}"}

        try:
            if name in {"run_terraform_plan", "run_terraform_validate", "detect_infrastructure_drift", "apply_terraform", "read_current_state"}:
                result = await handler()
            elif name == "generate_terraform":
                result = await handler(
                    str(inputs.get("resource_type", "")),
                    dict(inputs.get("config") or {}),
                )
            elif name == "estimate_cost":
                result = await handler(str(inputs.get("plan_json", "")))
            elif name == "list_aws_resources":
                result = await handler(
                    str(inputs.get("resource_type", "")),
                    inputs.get("region"),
                )
            else:
                result = await handler(**inputs)
            if hasattr(result, "model_dump"):
                return result.model_dump()
            return result if isinstance(result, dict) else {"result": result}
        except ApplyNotApprovedError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            logger.warning("iac_tool_error", tool=name, error=str(exc))
            return {"error": str(exc)}

    def _require_working_dir(self) -> str:
        if not self._working_dir:
            raise RuntimeError("Terraform working directory is not set")
        return self._working_dir

    async def generate_terraform(
        self, resource_type: str, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Write HCL from template + config into the workspace."""
        wd = self._require_working_dir()
        rendered = self._render_template(resource_type, config)

        files: dict[str, str] = {
            "main.tf": rendered.get("main", rendered.get("main.tf", "")),
            "variables.tf": rendered.get("variables", rendered.get("variables.tf", "")),
            "outputs.tf": rendered.get("outputs", rendered.get("outputs.tf", "")),
        }

        if not any(files.values()):
            main_body = rendered.get("content") or rendered.get("hcl", "")
            if main_body:
                files["main.tf"] = main_body
            else:
                files["main.tf"] = self._default_main_hcl(resource_type, config)

        written: list[str] = []
        for filename, content in files.items():
            if content.strip():
                path = await terraform.write_hcl(wd, filename, content)
                written.append(str(path))

        return {
            "resource_type": resource_type,
            "files_written": written,
            "config": config,
        }

    def _render_template(
        self, resource_type: str, config: dict[str, Any]
    ) -> dict[str, str]:
        """Load .tf.tpl templates and substitute ${key} placeholders."""
        mapping = {k: str(v) for k, v in config.items()}
        mapping.setdefault("environment", config.get("environment", "dev"))
        mapping.setdefault("project", config.get("project", "devops-agent"))
        mapping.setdefault("region", config.get("region", os.environ.get("AWS_DEFAULT_REGION", "us-east-1")))

        result: dict[str, str] = {}
        for suffix in ("main", "variables", "outputs"):
            path = TEMPLATES_DIR / f"{resource_type}.{suffix}.tf.tpl"
            if not path.exists():
                path = TEMPLATES_DIR / f"{resource_type}.tf.tpl"
                if path.exists() and suffix == "main":
                    result["main"] = Template(path.read_text(encoding="utf-8")).safe_substitute(
                        mapping
                    )
                continue
            result[suffix] = Template(path.read_text(encoding="utf-8")).safe_substitute(mapping)
        return result

    def _default_main_hcl(self, resource_type: str, config: dict[str, Any]) -> str:
        env = config.get("environment", "dev")
        project = config.get("project", "devops-agent")
        region = config.get("region", "us-east-1")
        return f'''terraform {{
  required_version = ">= 1.5.0"
  required_providers {{
    aws = {{
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }}
  }}
}}

provider "aws" {{
  region = var.aws_region
}}

# Generated stub for {resource_type}
resource "null_resource" "devops_agent_{resource_type}" {{
  triggers = {{
    environment = var.environment
    project     = var.project
  }}
}}
'''

    async def run_terraform_plan(self) -> dict[str, Any]:
        wd = self._require_working_dir()
        await terraform.init(wd)
        result = await terraform.plan(wd)
        self._last_plan = result
        self._update_plan_summary(result)
        return result.model_dump()

    async def run_terraform_validate(self) -> dict[str, Any]:
        wd = self._require_working_dir()
        result = await terraform.validate(wd)
        if self._last_plan_summary:
            self._last_plan_summary.valid = result.valid
            self._last_plan_summary.validation_errors = [
                d.summary for d in result.diagnostics if d.severity == "error"
            ]
        else:
            self._last_plan_summary = PlanSummary(
                valid=result.valid,
                validation_errors=[
                    d.summary for d in result.diagnostics if d.severity == "error"
                ],
            )
        return result.model_dump()

    async def detect_infrastructure_drift(self) -> dict[str, Any]:
        wd = self._require_working_dir()
        result = await terraform.detect_drift(wd)
        return result.model_dump()

    async def estimate_cost(self, plan_json: str) -> dict[str, Any]:
        estimate = await _estimate_infracost(plan_json)
        if self._last_plan_summary:
            self._last_plan_summary.estimated_monthly_cost_delta = estimate.monthly_cost_delta
        return estimate.model_dump()

    async def apply_terraform(self) -> dict[str, Any]:
        if not self._approval_granted:
            raise ApplyNotApprovedError(
                "apply_terraform requires approval_granted=True from the orchestrator"
            )

        wd = self._require_working_dir()
        output_lines: list[str] = []

        async for line in terraform.apply_stream(wd, auto_approve=True):
            output_lines.append(line)
            if self._slack_channel and len(output_lines) % 5 == 0:
                snippet = "\n".join(output_lines[-5:])
                await slack.send_message(
                    self._slack_channel,
                    f"*Terraform apply* (`{self._task_id or 'iac'}`)\n```{snippet}```",
                )

        apply_result: ApplyResult = await terraform.apply(wd, auto_approve=True)

        return {
            **apply_result.model_dump(),
            "streamed_lines": len(output_lines),
        }

    async def read_current_state(self) -> dict[str, Any]:
        wd = self._require_working_dir()
        result = await terraform.show(wd)
        return result.model_dump()

    async def list_aws_resources(
        self, resource_type: str, region: str | None = None
    ) -> dict[str, Any]:
        if region:
            os.environ["AWS_DEFAULT_REGION"] = region

        resource_type = resource_type.lower()
        if resource_type in {"ec2", "instance", "aws_instance"}:
            instances = await aws.list_running_instances()
            return {
                "resource_type": resource_type,
                "region": region or os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
                "resources": [i.model_dump() for i in instances],
            }

        if resource_type in {"s3", "bucket", "aws_s3_bucket"}:
            bucket = os.environ.get("DEVOPS_AGENT_S3_BUCKET", "devops-agent-artifacts")
            keys = await aws.list_objects(bucket, prefix="")
            return {
                "resource_type": resource_type,
                "bucket": bucket,
                "keys": keys,
            }

        return {
            "resource_type": resource_type,
            "error": f"Unsupported resource_type for listing: {resource_type}",
            "supported": ["ec2", "s3"],
        }

    def _update_plan_summary(self, plan: PlanResult) -> None:
        addresses = [
            *[r.address for r in plan.add],
            *[r.address for r in plan.change],
            *[r.address for r in plan.destroy],
        ]
        self._last_plan_summary = PlanSummary(
            adds=len(plan.add),
            changes=len(plan.change),
            destroys=len(plan.destroy),
            resource_addresses=addresses,
            estimated_monthly_cost_delta=plan.estimated_cost,
            valid=plan.success,
        )

    async def _post_completion_to_slack(
        self, final_text: str, tool_trace: list[dict[str, Any]]
    ) -> None:
        if not self._slack_channel:
            return

        summary = self._last_plan_summary
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "IaC apply complete",
                    "emoji": True,
                },
            },
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": final_text[:2800] or "_No summary text from agent._",
                },
            },
        ]

        if summary:
            blocks.append(
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*Adds:*\n{summary.adds}"},
                        {"type": "mrkdwn", "text": f"*Changes:*\n{summary.changes}"},
                        {"type": "mrkdwn", "text": f"*Destroys:*\n{summary.destroys}"},
                        {
                            "type": "mrkdwn",
                            "text": f"*Cost Δ/mo:*\n{summary.estimated_monthly_cost_delta or 'n/a'}",
                        },
                    ],
                }
            )

        await slack.send_message(
            self._slack_channel,
            f"IaC apply finished for task {self._task_id or 'unknown'}",
            blocks=blocks,
        )
        logger.info(
            "iac_slack_completion_posted",
            channel=self._slack_channel,
            tools=len(tool_trace),
        )


async def _estimate_infracost(plan_json: str) -> CostEstimate:
    api_key = os.environ.get("INFRACOST_API_KEY", "").strip()
    if not api_key:
        logger.info("infracost_mock", reason="INFRACOST_API_KEY not set")
        return CostEstimate(
            monthly_cost_delta=24.50,
            mock=True,
            breakdown=[{"name": "mock-estimate", "monthly_cost": 24.50}],
        )

    try:
        plan_data = json.loads(plan_json) if plan_json.strip() else {}
    except json.JSONDecodeError:
        plan_data = {"raw": plan_json[:2000]}

    async with httpx.AsyncClient(timeout=60.0) as client:
        response = await client.post(
            "https://pricing.api.infracost.io/v1/terraform/plan/json",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={"terraform_plan_json": plan_data},
        )
        response.raise_for_status()
        data = response.json()

    projects = data.get("projects") or []
    total_delta = 0.0
    breakdown: list[dict[str, Any]] = []
    for project in projects:
        for resource in project.get("resources", []):
            cost = resource.get("monthlyCost") or resource.get("monthly_cost")
            if cost is not None:
                total_delta += float(cost)
                breakdown.append(
                    {
                        "name": resource.get("name", "unknown"),
                        "monthly_cost": float(cost),
                    }
                )

    return CostEstimate(
        monthly_cost_delta=total_delta,
        mock=False,
        breakdown=breakdown,
    )
