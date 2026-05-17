"""DevOps Agent metrics specialist — CloudWatch metrics, health summaries, and Slack digests."""

from __future__ import annotations

import enum
import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from anthropic.types import ToolParam

from orchestrator.llm import LLMClient, get_llm_client, run_tool_loop
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import BaseModel, Field

import tools.aws as aws
import tools.slack as slack
from tools.aws import AlarmDetail, AlarmSummary, MetricAnomalyData, MetricData

logger = structlog.get_logger(__name__)

MAX_ITERATIONS = 12
SPARKLINE_CHARS = "▁▂▃▄▅▆▇█"
_SCHEDULER: AsyncIOScheduler | None = None

SYSTEM_PROMPT = (
    "You are DevOps Agent's metrics specialist. When asked about system health: always fetch "
    "the service health summary first, identify the most concerning metric, then drill down. "
    "Present metrics as: current value vs baseline, trend direction, and a plain-English "
    "health verdict (Healthy / Degraded / Critical). Suggest specific CloudWatch alarms to "
    "create if gaps are found."
)

TOOL_DEFINITIONS: list[ToolParam] = [
    {
        "name": "get_cloudwatch_metric",
        "description": "Fetch CloudWatch metric statistics as a time series.",
        "input_schema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "metric_name": {"type": "string"},
                "dimensions": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "period_minutes": {"type": "integer", "default": 5},
                "stat": {"type": "string", "default": "Average"},
                "time_range_hours": {"type": "number", "default": 6},
            },
            "required": ["namespace", "metric_name"],
        },
    },
    {
        "name": "list_dashboards",
        "description": "List Grafana and CloudWatch dashboard names and URLs.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_alarm_status",
        "description": "List CloudWatch alarms and describe any in ALARM state.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "compare_metric_to_baseline",
        "description": "Compare a metric's current window to a longer baseline using percentiles.",
        "input_schema": {
            "type": "object",
            "properties": {
                "metric_name": {"type": "string"},
                "namespace": {"type": "string", "default": "AWS/ApplicationELB"},
                "dimensions": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "current_window_hours": {"type": "number", "default": 1},
                "baseline_window_hours": {"type": "number", "default": 24},
            },
            "required": ["metric_name"],
        },
    },
    {
        "name": "get_service_health_summary",
        "description": (
            "Aggregate CPU, memory, error rate, and latency for a registered service."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service_name": {"type": "string"},
            },
            "required": ["service_name"],
        },
    },
    {
        "name": "detect_metric_anomaly",
        "description": "Detect anomalies using CloudWatch anomaly detection bands.",
        "input_schema": {
            "type": "object",
            "properties": {
                "namespace": {"type": "string"},
                "metric_name": {"type": "string"},
                "dimensions": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "sensitivity": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "default": "medium",
                },
                "time_range_hours": {"type": "number", "default": 6},
            },
            "required": ["namespace", "metric_name"],
        },
    },
]


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class HealthVerdict(str, enum.Enum):
    HEALTHY = "Healthy"
    DEGRADED = "Degraded"
    CRITICAL = "Critical"


class TrendDirection(str, enum.Enum):
    UP = "up"
    DOWN = "down"
    STABLE = "stable"


class TimeSeriesData(BaseModel):
    namespace: str
    metric_name: str
    dimensions: dict[str, str] = Field(default_factory=dict)
    period_minutes: int
    stat: str
    time_range_hours: float
    unit: str | None = None
    values: list[float] = Field(default_factory=list)
    timestamps: list[datetime] = Field(default_factory=list)
    latest_value: float | None = None


class DashboardInfo(BaseModel):
    name: str
    url: str
    source: str = "grafana"


class AlarmStatusReport(BaseModel):
    alarms: list[AlarmSummary] = Field(default_factory=list)
    in_alarm: list[AlarmDetail] = Field(default_factory=list)
    ok_count: int = 0
    alarm_count: int = 0


class BaselineComparison(BaseModel):
    metric_name: str
    namespace: str
    dimensions: dict[str, str] = Field(default_factory=dict)
    current_value: float
    baseline_value: float
    current_percentile: float
    baseline_percentile: float
    delta_percent: float
    trend: TrendDirection
    verdict: HealthVerdict


class AnomalyResult(BaseModel):
    namespace: str
    metric_name: str
    dimensions: dict[str, str] = Field(default_factory=dict)
    sensitivity: str
    is_anomalous: bool
    latest_value: float | None = None
    lower_band: float | None = None
    upper_band: float | None = None
    score: float | None = None
    datapoints: list[dict[str, Any]] = Field(default_factory=list)


class MetricSnapshot(BaseModel):
    metric_name: str
    namespace: str
    current_value: float | None = None
    baseline_value: float | None = None
    trend: TrendDirection = TrendDirection.STABLE
    verdict: HealthVerdict = HealthVerdict.HEALTHY
    unit: str | None = None


class ServiceHealthSummary(BaseModel):
    service_name: str
    verdict: HealthVerdict
    cpu: MetricSnapshot | None = None
    memory: MetricSnapshot | None = None
    error_rate: MetricSnapshot | None = None
    latency: MetricSnapshot | None = None
    concerns: list[str] = Field(default_factory=list)
    suggested_alarms: list[str] = Field(default_factory=list)


class AgentResult(BaseModel):
    status: str
    agent: str = "metrics"
    message: str = ""
    output: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def registered_services() -> list[str]:
    raw = os.environ.get("REGISTERED_SERVICES", "").strip()
    if raw:
        return [s.strip() for s in raw.split(",") if s.strip()]
    return ["devops-agent-api", "devops-agent-worker"]


def _service_metric_profile(service_name: str) -> list[dict[str, Any]]:
    """Default ECS/Lambda-style metric profile keyed by service name."""
    return [
        {
            "key": "cpu",
            "namespace": "AWS/ECS",
            "metric_name": "CPUUtilization",
            "dimensions": {
                "ClusterName": os.environ.get("ECS_CLUSTER", "devops-agent"),
                "ServiceName": service_name,
            },
            "stat": "Average",
            "warn": 70.0,
            "critical": 90.0,
        },
        {
            "key": "memory",
            "namespace": "AWS/ECS",
            "metric_name": "MemoryUtilization",
            "dimensions": {
                "ClusterName": os.environ.get("ECS_CLUSTER", "devops-agent"),
                "ServiceName": service_name,
            },
            "stat": "Average",
            "warn": 75.0,
            "critical": 90.0,
        },
        {
            "key": "error_rate",
            "namespace": "AWS/ApplicationELB",
            "metric_name": "HTTPCode_Target_5XX_Count",
            "dimensions": {
                "LoadBalancer": os.environ.get(
                    "ALB_NAME", f"app/{service_name}"
                ),
            },
            "stat": "Sum",
            "warn": 5.0,
            "critical": 20.0,
        },
        {
            "key": "latency",
            "namespace": "AWS/ApplicationELB",
            "metric_name": "TargetResponseTime",
            "dimensions": {
                "LoadBalancer": os.environ.get(
                    "ALB_NAME", f"app/{service_name}"
                ),
            },
            "stat": "Average",
            "warn": 1.0,
            "critical": 3.0,
        },
    ]


def _extract_values(metric: MetricData, stat: str) -> list[float]:
    stat_key = stat.lower()
    values: list[float] = []
    for dp in metric.datapoints:
        raw = getattr(dp, stat_key, None)
        if raw is None and stat_key == "average":
            raw = dp.average
        if raw is None and stat_key == "sum":
            raw = dp.sum
        if raw is not None:
            values.append(float(raw))
    return values


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    ordered = sorted(values)
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _trend_from_delta(delta_percent: float) -> TrendDirection:
    if delta_percent > 10:
        return TrendDirection.UP
    if delta_percent < -10:
        return TrendDirection.DOWN
    return TrendDirection.STABLE


def _verdict_from_thresholds(
    value: float,
    *,
    warn: float,
    critical: float,
    higher_is_worse: bool = True,
) -> HealthVerdict:
    if higher_is_worse:
        if value >= critical:
            return HealthVerdict.CRITICAL
        if value >= warn:
            return HealthVerdict.DEGRADED
        return HealthVerdict.HEALTHY
    if value <= critical:
        return HealthVerdict.CRITICAL
    if value <= warn:
        return HealthVerdict.DEGRADED
    return HealthVerdict.HEALTHY


def _worst_verdict(*verdicts: HealthVerdict) -> HealthVerdict:
    order = {
        HealthVerdict.HEALTHY: 0,
        HealthVerdict.DEGRADED: 1,
        HealthVerdict.CRITICAL: 2,
    }
    return max(verdicts, key=lambda v: order[v])


def sparkline(values: list[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    if hi == lo:
        return SPARKLINE_CHARS[0] * len(values)
    span = hi - lo
    chars: list[str] = []
    for value in values:
        idx = int((value - lo) / span * (len(SPARKLINE_CHARS) - 1))
        chars.append(SPARKLINE_CHARS[idx])
    return "".join(chars)


def _metric_to_timeseries(
    metric: MetricData,
    *,
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    period_minutes: int,
    stat: str,
    time_range_hours: float,
) -> TimeSeriesData:
    values = _extract_values(metric, stat)
    timestamps = [dp.timestamp for dp in metric.datapoints]
    unit = metric.datapoints[0].unit if metric.datapoints else None
    return TimeSeriesData(
        namespace=namespace,
        metric_name=metric_name,
        dimensions=dimensions,
        period_minutes=period_minutes,
        stat=stat,
        time_range_hours=time_range_hours,
        unit=unit,
        values=values,
        timestamps=timestamps,
        latest_value=values[-1] if values else None,
    )


# ---------------------------------------------------------------------------
# MetricsAgent
# ---------------------------------------------------------------------------


class MetricsAgent:
    """CloudWatch metrics agent using LLM tool use."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        max_iterations: int = MAX_ITERATIONS,
    ) -> None:
        self._client = llm_client or get_llm_client()
        self._max_iterations = max_iterations

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
        """Execute metrics investigation; returns a dict for orchestrator/router.py."""
        result = await self._execute(task)
        return result.model_dump()

    async def _execute(self, task: dict[str, Any]) -> AgentResult:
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
        user_message = (
            params.get("message")
            or params.get("query")
            or task.get("intent")
            or intent
            or "Summarize system health and highlight any concerning metrics."
        )

        logger.info("metrics_agent_run", intent=intent, params_keys=sorted(params))

        try:
            final_text, tool_trace = await self._agentic_loop(user_message, params)
            return AgentResult(
                status="completed",
                message=final_text or "Metrics analysis complete.",
                output={"tool_trace": tool_trace},
            )
        except Exception as exc:
            logger.exception("metrics_agent_failed", error=str(exc))
            return AgentResult(
                status="failed",
                message=str(exc),
                output={"error": str(exc)},
            )

    async def _agentic_loop(
        self,
        user_message: str,
        params: dict[str, Any],
    ) -> tuple[str, list[dict[str, Any]]]:
        context = json.dumps({k: v for k, v in params.items() if k != "message"})
        user_content = f"Request: {user_message}\nContext: {context}"
        return await run_tool_loop(
            self._client,
            system=SYSTEM_PROMPT,
            user_message=user_content,
            tools=TOOL_DEFINITIONS,
            dispatch=self._dispatch_tool,
            max_iterations=self._max_iterations,
            agent="observability_metrics",
        )

    async def _dispatch_tool(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "get_cloudwatch_metric": self.get_cloudwatch_metric,
            "list_dashboards": self.list_dashboards,
            "get_alarm_status": self.get_alarm_status,
            "compare_metric_to_baseline": self.compare_metric_to_baseline,
            "get_service_health_summary": self.get_service_health_summary,
            "detect_metric_anomaly": self.detect_metric_anomaly,
        }.get(name)

        if handler is None:
            return {"error": f"Unknown tool: {name}"}

        try:
            if name == "get_cloudwatch_metric":
                result = await handler(
                    str(inputs["namespace"]),
                    str(inputs["metric_name"]),
                    dict(inputs.get("dimensions") or {}),
                    int(inputs.get("period_minutes", 5)),
                    str(inputs.get("stat", "Average")),
                    float(inputs.get("time_range_hours", 6)),
                )
            elif name == "list_dashboards":
                result = await handler()
            elif name == "get_alarm_status":
                result = await handler()
            elif name == "compare_metric_to_baseline":
                result = await handler(
                    str(inputs["metric_name"]),
                    str(inputs.get("namespace", "AWS/ApplicationELB")),
                    dict(inputs.get("dimensions") or {}),
                    float(inputs.get("current_window_hours", 1)),
                    float(inputs.get("baseline_window_hours", 24)),
                )
            elif name == "get_service_health_summary":
                result = await handler(str(inputs["service_name"]))
            elif name == "detect_metric_anomaly":
                result = await handler(
                    str(inputs["namespace"]),
                    str(inputs["metric_name"]),
                    dict(inputs.get("dimensions") or {}),
                    str(inputs.get("sensitivity", "medium")),
                    float(inputs.get("time_range_hours", 6)),
                )
            else:
                result = await handler(**inputs)

            if hasattr(result, "model_dump"):
                return result.model_dump()
            if isinstance(result, list):
                return {"items": [r.model_dump() if hasattr(r, "model_dump") else r for r in result]}
            return result if isinstance(result, dict) else {"result": result}
        except Exception as exc:
            logger.warning("metrics_tool_error", tool=name, error=str(exc))
            return {"error": str(exc)}

    async def get_cloudwatch_metric(
        self,
        namespace: str,
        metric_name: str,
        dimensions: dict[str, str],
        period_minutes: int = 5,
        stat: str = "Average",
        time_range_hours: float = 6,
    ) -> TimeSeriesData:
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=time_range_hours)
        metric = await aws.get_metric_statistics(
            namespace,
            metric_name,
            dimensions,
            start,
            end,
            max(period_minutes * 60, 60),
            [stat],
        )
        series = _metric_to_timeseries(
            metric,
            namespace=namespace,
            metric_name=metric_name,
            dimensions=dimensions,
            period_minutes=period_minutes,
            stat=stat,
            time_range_hours=time_range_hours,
        )
        logger.info(
            "cloudwatch_metric_fetched",
            namespace=namespace,
            metric_name=metric_name,
            points=len(series.values),
        )
        return series

    async def list_dashboards(self) -> list[DashboardInfo]:
        grafana_url = os.environ.get("GRAFANA_URL", "").strip().rstrip("/")
        dashboards: list[DashboardInfo] = []

        if grafana_url:
            dashboards.extend(
                [
                    DashboardInfo(
                        name="DevOps Agent Overview",
                        url=f"{grafana_url}/d/opsagent-overview",
                        source="grafana",
                    ),
                    DashboardInfo(
                        name="Service SLOs",
                        url=f"{grafana_url}/d/opsagent-slos",
                        source="grafana",
                    ),
                ]
            )
        else:
            logger.info("grafana_url_unset", action="using_stub_dashboards")

        region = os.environ.get("AWS_DEFAULT_REGION", "us-east-1")
        dashboards.append(
            DashboardInfo(
                name="CloudWatch automatic dashboards",
                url=(
                    f"https://{region}.console.aws.amazon.com/cloudwatch/home"
                    f"?region={region}#dashboards:"
                ),
                source="cloudwatch",
            )
        )

        if aws.is_mock_mode():
            dashboards.append(
                DashboardInfo(
                    name="opsagent-production",
                    url=f"{grafana_url or 'https://grafana.example.com'}/d/prod",
                    source="grafana",
                )
            )

        return dashboards

    async def get_alarm_status(self) -> AlarmStatusReport:
        alarms = await aws.list_alarms()
        in_alarm: list[AlarmDetail] = []
        for summary in alarms:
            if summary.state_value == "ALARM":
                try:
                    in_alarm.append(await aws.describe_alarm(summary.alarm_name))
                except Exception as exc:
                    logger.warning(
                        "describe_alarm_failed",
                        alarm=summary.alarm_name,
                        error=str(exc),
                    )

        ok_count = sum(1 for a in alarms if a.state_value == "OK")
        alarm_count = sum(1 for a in alarms if a.state_value == "ALARM")

        return AlarmStatusReport(
            alarms=alarms,
            in_alarm=in_alarm,
            ok_count=ok_count,
            alarm_count=alarm_count,
        )

    async def compare_metric_to_baseline(
        self,
        metric_name: str,
        namespace: str = "AWS/ApplicationELB",
        dimensions: dict[str, str] | None = None,
        current_window_hours: float = 1,
        baseline_window_hours: float = 24,
    ) -> BaselineComparison:
        dimensions = dimensions or {}
        end = datetime.now(timezone.utc)
        current_start = end - timedelta(hours=current_window_hours)
        baseline_start = end - timedelta(hours=baseline_window_hours)
        period = 300

        current_metric, baseline_metric = await _gather_metrics(
            namespace,
            metric_name,
            dimensions,
            current_start,
            end,
            baseline_start,
            current_start,
            period,
        )

        current_values = _extract_values(current_metric, "Average")
        baseline_values = _extract_values(baseline_metric, "Average")

        current_value = statistics.mean(current_values) if current_values else 0.0
        baseline_value = statistics.mean(baseline_values) if baseline_values else 0.0
        current_pct = _percentile(current_values, 95) if current_values else 0.0
        baseline_pct = _percentile(baseline_values, 95) if baseline_values else 0.0

        if baseline_value:
            delta_percent = ((current_value - baseline_value) / baseline_value) * 100
        else:
            delta_percent = 0.0

        trend = _trend_from_delta(delta_percent)
        verdict = _verdict_from_thresholds(
            abs(delta_percent),
            warn=25.0,
            critical=75.0,
        )

        return BaselineComparison(
            metric_name=metric_name,
            namespace=namespace,
            dimensions=dimensions,
            current_value=round(current_value, 4),
            baseline_value=round(baseline_value, 4),
            current_percentile=round(current_pct, 4),
            baseline_percentile=round(baseline_pct, 4),
            delta_percent=round(delta_percent, 2),
            trend=trend,
            verdict=verdict,
        )

    async def get_service_health_summary(self, service_name: str) -> ServiceHealthSummary:
        snapshots: dict[str, MetricSnapshot] = {}
        concerns: list[str] = []
        suggested: list[str] = []
        verdicts: list[HealthVerdict] = []

        for spec in _service_metric_profile(service_name):
            comparison = await self.compare_metric_to_baseline(
                spec["metric_name"],
                namespace=spec["namespace"],
                dimensions=spec["dimensions"],
            )
            snapshot = MetricSnapshot(
                metric_name=spec["metric_name"],
                namespace=spec["namespace"],
                current_value=comparison.current_value,
                baseline_value=comparison.baseline_value,
                trend=comparison.trend,
                verdict=comparison.verdict,
            )
            snapshots[spec["key"]] = snapshot
            verdicts.append(comparison.verdict)

            warn = spec["warn"]
            critical = spec["critical"]
            value = comparison.current_value
            if value >= critical:
                concerns.append(
                    f"{spec['key']} critical: {value:.2f} (baseline {comparison.baseline_value:.2f})"
                )
                suggested.append(
                    f"CloudWatch alarm on {spec['namespace']}/{spec['metric_name']} "
                    f"> {critical} for {service_name}"
                )
            elif value >= warn:
                concerns.append(
                    f"{spec['key']} elevated: {value:.2f} vs baseline {comparison.baseline_value:.2f}"
                )

        overall = _worst_verdict(*verdicts) if verdicts else HealthVerdict.HEALTHY
        if not suggested and overall != HealthVerdict.HEALTHY:
            suggested.append(
                f"Composite alarm for {service_name} combining CPU, memory, and 5xx rate"
            )

        return ServiceHealthSummary(
            service_name=service_name,
            verdict=overall,
            cpu=snapshots.get("cpu"),
            memory=snapshots.get("memory"),
            error_rate=snapshots.get("error_rate"),
            latency=snapshots.get("latency"),
            concerns=concerns,
            suggested_alarms=suggested,
        )

    async def detect_metric_anomaly(
        self,
        namespace: str,
        metric_name: str,
        dimensions: dict[str, str],
        sensitivity: str = "medium",
        time_range_hours: float = 6,
    ) -> AnomalyResult:
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=time_range_hours)
        band: MetricAnomalyData = await aws.get_metric_anomaly_band(
            namespace,
            metric_name,
            dimensions,
            start,
            end,
            period=300,
            sensitivity=sensitivity,
        )

        latest = band.latest_value
        last_point = band.datapoints[-1] if band.datapoints else None
        lower = last_point.lower_band if last_point else None
        upper = last_point.upper_band if last_point else None
        score: float | None = None
        if latest is not None and upper is not None and lower is not None:
            width = max(upper - lower, 1e-6)
            score = abs(latest - (upper + lower) / 2) / width

        return AnomalyResult(
            namespace=namespace,
            metric_name=metric_name,
            dimensions=dimensions,
            sensitivity=sensitivity,
            is_anomalous=band.is_anomalous,
            latest_value=latest,
            lower_band=lower,
            upper_band=upper,
            score=round(score, 3) if score is not None else None,
            datapoints=[p.model_dump() for p in band.datapoints],
        )


async def _gather_metrics(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    current_start: datetime,
    end: datetime,
    baseline_start: datetime,
    baseline_end: datetime,
    period: int,
) -> tuple[MetricData, MetricData]:
    import asyncio

    current_metric, baseline_metric = await asyncio.gather(
        aws.get_metric_statistics(
            namespace,
            metric_name,
            dimensions,
            current_start,
            end,
            period,
            ["Average"],
        ),
        aws.get_metric_statistics(
            namespace,
            metric_name,
            dimensions,
            baseline_start,
            baseline_end,
            period,
            ["Average"],
        ),
    )
    return current_metric, baseline_metric


# ---------------------------------------------------------------------------
# MetricsSummarizer — scheduled digests and alarm webhooks
# ---------------------------------------------------------------------------


class MetricsSummarizer:
    """Daily health digests and enriched CloudWatch alarm notifications."""

    def __init__(self, *, agent: MetricsAgent | None = None) -> None:
        self._agent = agent

    def _metrics_agent(self) -> MetricsAgent:
        if self._agent is None:
            self._agent = MetricsAgent()
        return self._agent

    async def daily_health_report(self) -> dict[str, Any]:
        """Build and post a Slack digest for all registered services."""
        channel = os.environ.get("OPS_SLACK_CHANNEL", "").strip()
        services = registered_services()
        summaries: list[ServiceHealthSummary] = []

        for service in services:
            try:
                summary = await self._metrics_agent().get_service_health_summary(service)
                summaries.append(summary)
            except Exception:
                logger.exception("daily_health_service_failed", service=service)

        text = self._format_daily_digest(summaries)
        blocks = self._daily_digest_blocks(summaries)

        if channel:
            await slack.send_message(channel, text, blocks=blocks)
            logger.info("daily_health_report_posted", channel=channel, services=len(services))
        else:
            logger.warning("daily_health_report_skipped", reason="OPS_SLACK_CHANNEL unset")

        return {
            "services": [s.model_dump() for s in summaries],
            "posted": bool(channel),
            "channel": channel or None,
        }

    async def alert_webhook_handler(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Enrich a CloudWatch alarm webhook and post to OPS_SLACK_CHANNEL."""
        channel = os.environ.get("OPS_SLACK_CHANNEL", "").strip()
        alarm_name = str(payload.get("AlarmName", "unknown"))
        new_state = str(payload.get("NewStateValue", "UNKNOWN"))
        reason = str(payload.get("NewStateReason", ""))

        trigger = payload.get("Trigger") or {}
        namespace = str(trigger.get("Namespace", ""))
        metric_name = str(trigger.get("MetricName", ""))
        dimensions = {
            d["name"]: d["value"]
            for d in (trigger.get("Dimensions") or [])
            if isinstance(d, dict) and "name" in d and "value" in d
        }

        trend_text = "n/a"
        likely_cause = reason or "Threshold breached"
        metric_context: dict[str, Any] = {}

        if namespace and metric_name:
            try:
                comparison = await self._metrics_agent().compare_metric_to_baseline(
                    metric_name,
                    namespace=namespace,
                    dimensions=dimensions,
                )
                series = await self._metrics_agent().get_cloudwatch_metric(
                    namespace,
                    metric_name,
                    dimensions,
                    time_range_hours=6,
                )
                trend_text = (
                    f"{comparison.current_value:.2f} vs baseline {comparison.baseline_value:.2f} "
                    f"({comparison.delta_percent:+.1f}%, trend {comparison.trend.value})"
                )
                likely_cause = self._infer_likely_cause(metric_name, comparison)
                metric_context = {
                    "comparison": comparison.model_dump(),
                    "sparkline": sparkline(series.values[-12:]),
                }
            except Exception:
                logger.exception(
                    "alert_webhook_metric_context_failed",
                    namespace=namespace,
                    metric_name=metric_name,
                )

        text = (
            f":rotating_light: *CloudWatch alarm: {alarm_name}* — `{new_state}`\n"
            f"*Metric:* `{namespace}/{metric_name}`\n"
            f"*Trend:* {trend_text}\n"
            f"*Likely cause:* {likely_cause}\n"
            f"*Reason:* {reason[:500]}"
        )
        if metric_context.get("sparkline"):
            text += f"\n*Recent:* `{metric_context['sparkline']}`"

        posted = False
        if channel:
            await slack.send_message(channel, text)
            posted = True
            logger.info("alert_webhook_posted", alarm=alarm_name, channel=channel)
        else:
            logger.warning("alert_webhook_skipped", reason="OPS_SLACK_CHANNEL unset")

        return {
            "alarm_name": alarm_name,
            "state": new_state,
            "posted": posted,
            "metric_context": metric_context,
        }

    @staticmethod
    def _infer_likely_cause(metric_name: str, comparison: BaselineComparison) -> str:
        name = metric_name.lower()
        if comparison.delta_percent > 50:
            if "error" in name or "5xx" in name:
                return "Elevated error rate — check recent deploys and upstream dependencies"
            if "cpu" in name:
                return "CPU spike — possible traffic surge or inefficient workload"
            if "latency" in name or "duration" in name:
                return "Latency regression — investigate downstream services and DB"
            return "Sharp increase vs 24h baseline"
        if comparison.delta_percent < -30:
            return "Metric dropped significantly vs baseline — verify traffic and scrapers"
        return "Moderate deviation from 24h baseline"

    def _format_daily_digest(self, summaries: list[ServiceHealthSummary]) -> str:
        lines = ["*DevOps Agent daily health report*"]
        for summary in summaries:
            icon = {
                HealthVerdict.HEALTHY: ":white_check_mark:",
                HealthVerdict.DEGRADED: ":warning:",
                HealthVerdict.CRITICAL: ":rotating_light:",
            }[summary.verdict]
            lines.append(f"{icon} *{summary.service_name}* — {summary.verdict.value}")
            if summary.concerns:
                for concern in summary.concerns[:3]:
                    lines.append(f"  • {concern}")
        return "\n".join(lines)

    def _daily_digest_blocks(
        self, summaries: list[ServiceHealthSummary]
    ) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": "Daily health report",
                    "emoji": True,
                },
            }
        ]
        for summary in summaries:
            fields: list[dict[str, Any]] = []
            for label, snap in [
                ("CPU", summary.cpu),
                ("Memory", summary.memory),
                ("Errors", summary.error_rate),
                ("Latency", summary.latency),
            ]:
                if snap is None:
                    continue
                spark = sparkline(
                    [snap.current_value or 0, snap.baseline_value or 0]
                )
                fields.append(
                    {
                        "type": "mrkdwn",
                        "text": (
                            f"*{label}:* {snap.current_value:.2f} vs "
                            f"{snap.baseline_value:.2f} {spark} ({snap.verdict.value})"
                        ),
                    }
                )
            blocks.append(
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*{summary.service_name}* — *{summary.verdict.value}*",
                    },
                    "fields": fields[:4] or None,
                }
            )
        return blocks


def schedule_daily_health_report() -> AsyncIOScheduler:
    """Register daily health digest at 09:00 UTC (override via METRICS_REPORT_CRON)."""
    global _SCHEDULER
    if _SCHEDULER is not None and _SCHEDULER.running:
        logger.info("metrics_scheduler_already_running")
        return _SCHEDULER

    summarizer = MetricsSummarizer()
    cron = os.environ.get("METRICS_REPORT_CRON", "0 9 * * *")
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        summarizer.daily_health_report,
        trigger="cron",
        **(_parse_cron(cron)),
        id="metrics_daily_health_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _SCHEDULER = scheduler
    logger.info("metrics_scheduler_started", cron=cron)
    return scheduler


def _parse_cron(cron: str) -> dict[str, Any]:
    """Parse 'minute hour day month day_of_week' into APScheduler cron kwargs."""
    parts = cron.split()
    if len(parts) != 5:
        logger.warning("invalid_metrics_cron", cron=cron, fallback="0 9 * * *")
        parts = ["0", "9", "*", "*", "*"]
    minute, hour, day, month, day_of_week = parts
    return {
        "minute": minute,
        "hour": hour,
        "day": day,
        "month": month,
        "day_of_week": day_of_week,
    }
