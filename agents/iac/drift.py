"""Terraform drift detection and cloud cost analysis for the IaC agent."""

from __future__ import annotations

import enum
import json
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import AgentType, Runbook, Task
from db.session import get_session_factory
import tools.aws as aws
import tools.pagerduty as pagerduty
import tools.slack as slack
import tools.terraform as terraform
from tools.pagerduty import Severity

logger = structlog.get_logger(__name__)

INFRACOST_API_URL = os.environ.get(
    "INFRACOST_API_URL",
    "https://pricing.api.infracost.io/v1/terraform/plan.json",
)
DRIFT_CHECK_INTERVAL_HOURS = int(os.environ.get("DRIFT_CHECK_INTERVAL_HOURS", "6"))

_IAM_PREFIXES = ("aws_iam_", "aws_iam")
_CRITICAL_TYPES = frozenset(
    {
        "aws_security_group",
        "aws_security_group_rule",
        "aws_network_acl",
        "aws_network_acl_rule",
    }
)
_WARNING_ATTRS = frozenset({"tags", "tags_all", "configuration"})
_SCHEDULER: AsyncIOScheduler | None = None


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class DriftSeverity(str, enum.Enum):
    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class AttributeDrift(BaseModel):
    attribute: str
    expected: Any = None
    actual: Any = None
    severity: DriftSeverity = DriftSeverity.INFO


class DriftedResource(BaseModel):
    address: str
    resource_type: str
    name: str
    severity: DriftSeverity
    attributes: list[AttributeDrift] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)


class DriftReport(BaseModel):
    working_dir: str
    has_drift: bool
    drifted_resources: list[DriftedResource] = Field(default_factory=list)
    severity_counts: dict[str, int] = Field(default_factory=dict)
    recommended_action: str = ""
    checked_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    duration_seconds: float = 0.0


class ResourceCostBreakdown(BaseModel):
    name: str
    resource_type: str
    monthly_cost_before: float | None = None
    monthly_cost_after: float | None = None
    monthly_cost_delta: float | None = None


class CostDelta(BaseModel):
    monthly_cost_before: float
    monthly_cost_after: float
    monthly_cost_delta: float
    currency: str = "USD"
    resources_breakdown: list[ResourceCostBreakdown] = Field(default_factory=list)

    def format_slack_blocks(self, *, title: str = "Terraform plan cost impact") -> list[dict[str, Any]]:
        sign = "+" if self.monthly_cost_delta >= 0 else ""
        lines = [
            f"*Before:* `${self.monthly_cost_before:,.2f}/mo`",
            f"*After:* `${self.monthly_cost_after:,.2f}/mo`",
            f"*Delta:* `{sign}${self.monthly_cost_delta:,.2f}/mo` ({self.currency})",
        ]
        if self.resources_breakdown:
            top = self.resources_breakdown[:5]
            resource_lines = [
                f"• `{r.name}` ({r.resource_type}): "
                f"{(r.monthly_cost_delta or 0):+,.2f}/mo"
                for r in top
            ]
            lines.append("*Top changes:*\n" + "\n".join(resource_lines))

        return [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": title, "emoji": True},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(lines)},
            },
        ]


class CostDriver(BaseModel):
    name: str
    amount: float
    unit: str = "USD"


class CostReport(BaseModel):
    period_days: int
    start: date
    end: date
    total: float
    currency: str
    by_service: list[CostDriver] = Field(default_factory=list)
    by_region: list[CostDriver] = Field(default_factory=list)
    by_tag: list[CostDriver] = Field(default_factory=list)
    top_cost_drivers: list[CostDriver] = Field(default_factory=list)
    week_over_week_increase_pct: float | None = None
    week_over_week_alert: bool = False

    def to_slack_markdown(self) -> str:
        lines = [
            f"*AWS cost report* ({self.period_days} days)",
            f"Period: `{self.start}` → `{self.end}`",
            f"*Total:* `${self.total:,.2f}` {self.currency}",
        ]
        if self.week_over_week_increase_pct is not None:
            pct = self.week_over_week_increase_pct
            flag = " :warning:" if self.week_over_week_alert else ""
            lines.append(f"*Week-over-week:* `{pct:+.1f}%`{flag}")
        if self.top_cost_drivers:
            lines.append("*Top cost drivers:*")
            for driver in self.top_cost_drivers:
                lines.append(f"• {driver.name}: `${driver.amount:,.2f}`")
        if self.by_service:
            lines.append("*By service (top 3):*")
            for group in self.by_service[:3]:
                lines.append(f"• {group.name}: `${group.amount:,.2f}`")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Severity & parsing helpers
# ---------------------------------------------------------------------------


def classify_resource_severity(resource_type: str, attributes: list[AttributeDrift]) -> DriftSeverity:
    if resource_type in _CRITICAL_TYPES or any(
        resource_type.startswith(prefix) for prefix in _IAM_PREFIXES
    ):
        return DriftSeverity.CRITICAL
    if any(attr.attribute in _WARNING_ATTRS for attr in attributes):
        return DriftSeverity.WARNING
    if any(attr.severity == DriftSeverity.WARNING for attr in attributes):
        return DriftSeverity.WARNING
    if attributes:
        return DriftSeverity.INFO
    return DriftSeverity.WARNING


def classify_attribute_severity(resource_type: str, attribute: str) -> DriftSeverity:
    if resource_type in _CRITICAL_TYPES or any(
        resource_type.startswith(prefix) for prefix in _IAM_PREFIXES
    ):
        return DriftSeverity.CRITICAL
    if attribute in _WARNING_ATTRS or attribute.endswith("_config"):
        return DriftSeverity.WARNING
    return DriftSeverity.INFO


def _severity_counts(resources: list[DriftedResource]) -> dict[str, int]:
    counts = {s.value: 0 for s in DriftSeverity}
    for resource in resources:
        counts[resource.severity.value] = counts.get(resource.severity.value, 0) + 1
    return counts


def _recommended_action(counts: dict[str, int]) -> str:
    if counts.get(DriftSeverity.CRITICAL.value, 0) > 0:
        return (
            "Critical security or IAM drift detected. Halt applies, review changes "
            "immediately, and reconcile state with `terraform apply -refresh-only` "
            "or targeted imports after approval."
        )
    if counts.get(DriftSeverity.WARNING.value, 0) > 0:
        return (
            "Configuration drift detected. Schedule a plan review and align tags or "
            "config with the declared Terraform code."
        )
    if counts.get(DriftSeverity.INFO.value, 0) > 0:
        return "Minor attribute drift detected. Review during the next maintenance window."
    return "No drift detected. Infrastructure matches Terraform state."


def _build_drifted_resources(stdout: str) -> list[DriftedResource]:
    resources: list[DriftedResource] = []
    for item in terraform.parse_refresh_only_drift(stdout):
        attr_drifts = [
            AttributeDrift(
                attribute=a["attribute"],
                expected=a.get("expected"),
                actual=a.get("actual"),
                severity=classify_attribute_severity(
                    item["resource_type"], a["attribute"]
                ),
            )
            for a in item.get("attributes", [])
        ]
        severity = classify_resource_severity(item["resource_type"], attr_drifts)
        resources.append(
            DriftedResource(
                address=item["address"],
                resource_type=item["resource_type"],
                name=item["name"],
                severity=severity,
                attributes=attr_drifts,
                actions=item.get("actions", []),
            )
        )
    return resources


async def resolve_terraform_work_dirs(session: AsyncSession | None = None) -> list[str]:
    """Collect Terraform working directories from env or database."""
    env_dirs = os.environ.get("TERRAFORM_WORK_DIRS", "").strip()
    if env_dirs:
        dirs = [d.strip() for d in env_dirs.split(",") if d.strip()]
        logger.info("terraform_work_dirs_from_env", count=len(dirs))
        return dirs

    if session is None:
        factory = get_session_factory()
        async with factory() as db_session:
            return await resolve_terraform_work_dirs(db_session)

    dirs: set[str] = set()

    task_stmt = select(Task).where(Task.agent_type == AgentType.IAC)
    task_result = await session.execute(task_stmt)
    for task in task_result.scalars().all():
        for key in ("working_dir", "terraform_dir", "work_dir"):
            value = task.payload.get(key)
            if isinstance(value, str) and value.strip():
                dirs.add(value.strip())

    runbook_stmt = select(Runbook).where(Runbook.agent_type == AgentType.IAC)
    runbook_result = await session.execute(runbook_stmt)
    for runbook in runbook_result.scalars().all():
        for step in runbook.steps:
            if not isinstance(step, dict):
                continue
            for key in ("working_dir", "terraform_dir", "work_dir"):
                value = step.get(key)
                if isinstance(value, str) and value.strip():
                    dirs.add(value.strip())

    resolved = sorted(dirs)
    logger.info("terraform_work_dirs_from_db", count=len(resolved))
    return resolved


# ---------------------------------------------------------------------------
# DriftDetector
# ---------------------------------------------------------------------------


class DriftDetector:
    """Detects Terraform state vs reality drift and schedules periodic checks."""

    async def detect(self, working_dir: str, notify_channel: str) -> DriftReport:
        logger.info(
            "drift_detect_start",
            working_dir=working_dir,
            notify_channel=notify_channel,
        )

        result = await terraform.detect_drift_refresh_only(working_dir)
        drifted = _build_drifted_resources(result.stdout)
        counts = _severity_counts(drifted)
        report = DriftReport(
            working_dir=working_dir,
            has_drift=result.has_drift and len(drifted) > 0,
            drifted_resources=drifted,
            severity_counts=counts,
            recommended_action=_recommended_action(counts),
            duration_seconds=result.duration_seconds,
        )

        if report.has_drift and notify_channel:
            await self._notify_report(report, notify_channel)

        logger.info(
            "drift_detect_complete",
            working_dir=working_dir,
            has_drift=report.has_drift,
            severity_counts=counts,
        )
        return report

    async def run_scheduled_checks(self) -> list[DriftReport]:
        """Run drift detection across all configured working directories."""
        factory = get_session_factory()
        reports: list[DriftReport] = []

        async with factory() as session:
            work_dirs = await resolve_terraform_work_dirs(session)
            ops_channel = os.environ.get("OPS_SLACK_CHANNEL", "").strip()

            for work_dir in work_dirs:
                channel = ops_channel or os.environ.get("SLACK_DEFAULT_CHANNEL", "")
                try:
                    report = await self.detect(work_dir, channel)
                    reports.append(report)
                except Exception:
                    logger.exception("scheduled_drift_check_failed", working_dir=work_dir)

            if reports:
                await self._dispatch_scheduled_notifications(reports, ops_channel)

        return reports

    async def _notify_report(self, report: DriftReport, channel: str) -> None:
        critical = [
            r for r in report.drifted_resources if r.severity == DriftSeverity.CRITICAL
        ]
        if critical:
            await self._page_critical_drift(report, channel)
        elif report.has_drift:
            await self._slack_drift_summary(report, channel, title="Terraform drift detected")

    async def _dispatch_scheduled_notifications(
        self,
        reports: list[DriftReport],
        ops_channel: str,
    ) -> None:
        if not ops_channel:
            logger.warning("scheduled_drift_skipped_notify", reason="OPS_SLACK_CHANNEL unset")
            return

        critical_reports = [
            r
            for r in reports
            if r.severity_counts.get(DriftSeverity.CRITICAL.value, 0) > 0
        ]
        for report in critical_reports:
            await self._page_critical_drift(report, ops_channel)

        warning_resources: list[DriftedResource] = []
        for report in reports:
            warning_resources.extend(
                r
                for r in report.drifted_resources
                if r.severity == DriftSeverity.WARNING
            )

        if warning_resources:
            await self._slack_warning_digest(ops_channel, reports, warning_resources)

    async def _page_critical_drift(self, report: DriftReport, channel: str) -> None:
        critical = [
            r for r in report.drifted_resources if r.severity == DriftSeverity.CRITICAL
        ]
        summary = (
            f"Critical Terraform drift in `{report.working_dir}`: "
            f"{len(critical)} resource(s) affected."
        )
        body = json.dumps(
            {
                "working_dir": report.working_dir,
                "resources": [r.model_dump() for r in critical],
                "recommended_action": report.recommended_action,
            },
            default=str,
            indent=2,
        )

        routing_key = os.environ.get("PAGERDUTY_ROUTING_KEY", "").strip()
        if routing_key:
            try:
                await pagerduty.create_incident(
                    title=f"Terraform critical drift: {report.working_dir}",
                    severity=Severity.CRITICAL,
                    body=body,
                    service_key=routing_key,
                )
            except Exception:
                logger.exception("pagerduty_drift_alert_failed", working_dir=report.working_dir)

        await self._slack_drift_summary(
            report,
            channel,
            title=":rotating_light: Critical Terraform drift",
        )

    async def _slack_drift_summary(
        self,
        report: DriftReport,
        channel: str,
        *,
        title: str,
    ) -> None:
        resource_lines = [
            f"• `{r.address}` ({r.severity.value}): "
            + ", ".join(a.attribute for a in r.attributes[:3])
            for r in report.drifted_resources[:10]
        ]
        text = (
            f"{title}\n"
            f"*Directory:* `{report.working_dir}`\n"
            f"*Counts:* {report.severity_counts}\n"
            f"{report.recommended_action}\n"
            + ("\n".join(resource_lines) if resource_lines else "No resource details.")
        )
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": title, "emoji": True},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": text[:3000]},
            },
        ]
        try:
            await slack.send_message(channel, text, blocks=blocks)
        except Exception:
            logger.exception("slack_drift_notify_failed", channel=channel)

    async def _slack_warning_digest(
        self,
        channel: str,
        reports: list[DriftReport],
        warnings: list[DriftedResource],
    ) -> None:
        lines = [
            "*Terraform drift digest (warnings)*",
            f"Directories checked: {len(reports)}",
            f"Warning resources: {len(warnings)}",
        ]
        for resource in warnings[:15]:
            attrs = ", ".join(a.attribute for a in resource.attributes[:3])
            lines.append(f"• `{resource.address}` — {attrs or 'config drift'}")
        text = "\n".join(lines)
        try:
            await slack.send_message(channel, text)
        except Exception:
            logger.exception("slack_warning_digest_failed", channel=channel)


def schedule_drift_check() -> AsyncIOScheduler:
    """Register a periodic drift check job (every 6 hours by default)."""
    global _SCHEDULER
    if _SCHEDULER is not None and _SCHEDULER.running:
        logger.info("drift_scheduler_already_running")
        return _SCHEDULER

    detector = DriftDetector()
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        detector.run_scheduled_checks,
        trigger="interval",
        hours=DRIFT_CHECK_INTERVAL_HOURS,
        id="terraform_drift_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _SCHEDULER = scheduler
    logger.info(
        "drift_scheduler_started",
        interval_hours=DRIFT_CHECK_INTERVAL_HOURS,
    )
    return scheduler


# ---------------------------------------------------------------------------
# CostAnalyzer
# ---------------------------------------------------------------------------


class CostAnalyzer:
    """Estimates plan cost deltas and summarizes account spend."""

    async def analyze_plan_cost(self, plan_json: dict[str, Any]) -> CostDelta:
        api_key = os.environ.get("INFRACOST_API_KEY", "").strip()
        if not api_key:
            logger.warning("infracost_skipped", reason="INFRACOST_API_KEY not set")
            return CostDelta(
                monthly_cost_before=0.0,
                monthly_cost_after=0.0,
                monthly_cost_delta=0.0,
            )

        logger.info("infracost_plan_cost_request")
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                INFRACOST_API_URL,
                headers={"X-Api-Key": api_key, "Content-Type": "application/json"},
                json=plan_json,
            )
            response.raise_for_status()
            data = response.json()

        projects = data.get("projects") or data.get("breakdown", {}).get("projects") or []
        if not projects and "totalHourlyCost" in data:
            projects = [data]

        before_total = 0.0
        after_total = 0.0
        currency = "USD"
        breakdown: list[ResourceCostBreakdown] = []

        for project in projects:
            summary = project.get("summary") or project.get("breakdown", {}).get("summary") or {}
            currency = summary.get("currency", currency) or currency
            before_total += float(
                summary.get("totalMonthlyCost")
                or summary.get("totalDetectedResourcesMonthlyCost")
                or 0
            )
            past = project.get("pastBreakdown") or project.get("past_breakdown") or {}
            past_summary = past.get("summary") or {}
            if past_summary:
                before_total = max(
                    before_total,
                    float(past_summary.get("totalMonthlyCost", before_total)),
                )

            diff = project.get("diff") or project.get("breakdown", {}).get("diff") or {}
            diff_summary = diff.get("summary") or {}
            if diff_summary:
                after_total += float(
                    diff_summary.get("totalMonthlyCost")
                    or diff_summary.get("totalDetectedResourcesMonthlyCost")
                    or 0
                )

            for resource in diff.get("resources") or []:
                monthly_cost = resource.get("monthlyCost") or resource.get("monthly_cost")
                breakdown.append(
                    ResourceCostBreakdown(
                        name=resource.get("name", ""),
                        resource_type=resource.get("resourceType")
                        or resource.get("resource_type", ""),
                        monthly_cost_before=_parse_optional_cost(
                            resource.get("pastMonthlyCost")
                            or resource.get("past_monthly_cost")
                        ),
                        monthly_cost_after=_parse_optional_cost(monthly_cost),
                        monthly_cost_delta=_parse_optional_cost(
                            resource.get("monthlyCostDiff")
                            or resource.get("monthly_cost_diff")
                        ),
                    )
                )

        if not after_total and before_total:
            after_total = before_total
        if not before_total and after_total:
            before_total = after_total

        total_from_root = data.get("totalMonthlyCost") or data.get("total_monthly_cost")
        if total_from_root is not None and not after_total:
            after_total = float(total_from_root)

        delta = after_total - before_total
        logger.info(
            "infracost_plan_cost_complete",
            before=before_total,
            after=after_total,
            delta=delta,
        )
        return CostDelta(
            monthly_cost_before=before_total,
            monthly_cost_after=after_total,
            monthly_cost_delta=delta,
            currency=currency,
            resources_breakdown=breakdown,
        )

    async def analyze_account_cost(self, days: int = 30) -> CostReport:
        end = date.today()
        start = end - timedelta(days=days)
        usage = await aws.get_cost_and_usage(start, end, granularity="DAILY")

        by_service = [
            CostDriver(name=" / ".join(g.keys) or "unknown", amount=g.amount, unit=g.unit)
            for g in usage.by_service
        ]
        by_region = [
            CostDriver(name=" / ".join(g.keys) or "unknown", amount=g.amount, unit=g.unit)
            for g in usage.by_region
        ]
        by_tag = [
            CostDriver(name=" / ".join(g.keys) or "unknown", amount=g.amount, unit=g.unit)
            for g in usage.by_tag
        ]
        top_drivers = sorted(by_service, key=lambda d: d.amount, reverse=True)[:5]

        wow_pct, wow_alert = await self._week_over_week_change(end)

        logger.info(
            "account_cost_analysis_complete",
            days=days,
            total=usage.total,
            wow_pct=wow_pct,
            wow_alert=wow_alert,
        )
        return CostReport(
            period_days=days,
            start=start,
            end=end,
            total=usage.total,
            currency=usage.currency,
            by_service=by_service,
            by_region=by_region,
            by_tag=by_tag,
            top_cost_drivers=top_drivers,
            week_over_week_increase_pct=wow_pct,
            week_over_week_alert=wow_alert,
        )

    async def _week_over_week_change(self, end: date) -> tuple[float | None, bool]:
        this_week_start = end - timedelta(days=7)
        last_week_start = end - timedelta(days=14)
        last_week_end = this_week_start

        try:
            this_week = await aws.get_cost_and_usage(
                this_week_start, end, granularity="DAILY"
            )
            last_week = await aws.get_cost_and_usage(
                last_week_start, last_week_end, granularity="DAILY"
            )
        except Exception:
            logger.exception("week_over_week_cost_failed")
            return None, False

        if last_week.total <= 0:
            return None, False

        pct = ((this_week.total - last_week.total) / last_week.total) * 100.0
        return pct, pct > 20.0


def _parse_optional_cost(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
