"""CloudWatch Logs analysis, Insights query building, and anomaly detection."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from anthropic.types import ToolParam

from orchestrator.llm import LLMClient, get_llm_client, run_tool_loop
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import BaseModel, Field

import tools.aws as aws
import tools.slack as slack
from tools.aws import LogEvent

logger = structlog.get_logger(__name__)

MAX_ITERATIONS = 15
ANOMALY_CHECK_INTERVAL_MINUTES = 5
SPIKE_MULTIPLIER = 3.0
MAX_EVENTS = 200

_SCHEDULER: AsyncIOScheduler | None = None

SYSTEM_PROMPT = """You are DevOps Agent's observability specialist. When analyzing logs: always start with the error summary tool to understand the scope, then drill into specific patterns. Present findings as: 1) What's happening (1-2 sentences), 2) Root cause hypothesis, 3) Affected services/users, 4) Recommended action. Format log excerpts in code blocks. Never show raw JSON — always summarize."""

ERROR_LEVEL_PATTERN = re.compile(
    r"\b(ERROR|ERR|WARN|WARNING|FATAL|CRITICAL)\b",
    re.IGNORECASE,
)
ACCESS_LATENCY_RE = re.compile(
    r"(?:duration|latency|request_time)[=:\s]+(\d+(?:\.\d+)?)\s*(?:ms|s)?",
    re.IGNORECASE,
)
ACCESS_STATUS_RE = re.compile(r'\b(?:status|http)[=:\s"]*(\d{3})\b', re.IGNORECASE)
MESSAGE_FINGERPRINT_RE = re.compile(r"\d{2,}|[a-f0-9]{8,}|[0-9a-f]{8}-[0-9a-f-]{27}", re.IGNORECASE)

TOOL_DEFINITIONS: list[ToolParam] = [
    {
        "name": "query_cloudwatch_logs",
        "description": (
            "Run a CloudWatch Logs Insights query; returns up to 200 events as structured data."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "log_group": {"type": "string"},
                "query_string": {"type": "string"},
                "time_range_minutes": {
                    "type": "integer",
                    "description": "Lookback window in minutes (default 60).",
                },
                "time_range_natural": {
                    "type": "string",
                    "description": 'Optional NL range e.g. "last hour", "since 3pm".',
                },
            },
            "required": ["log_group", "query_string"],
        },
    },
    {
        "name": "list_log_groups",
        "description": "List CloudWatch log groups, optionally filtered by prefix.",
        "input_schema": {
            "type": "object",
            "properties": {"prefix": {"type": "string"}},
        },
    },
    {
        "name": "search_logs_for_pattern",
        "description": "Search a log group for a substring or regex pattern.",
        "input_schema": {
            "type": "object",
            "properties": {
                "log_group": {"type": "string"},
                "pattern": {"type": "string"},
                "time_range_minutes": {"type": "integer"},
                "time_range_natural": {"type": "string"},
            },
            "required": ["log_group", "pattern"],
        },
    },
    {
        "name": "get_error_summary",
        "description": "Summarize ERROR/WARN/FATAL counts grouped by message pattern.",
        "input_schema": {
            "type": "object",
            "properties": {
                "log_group": {"type": "string"},
                "time_range_minutes": {"type": "integer"},
                "time_range_natural": {"type": "string"},
            },
            "required": ["log_group"],
        },
    },
    {
        "name": "get_request_metrics",
        "description": "Compute latency p50/p95/p99 and error rate from access-style logs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "log_group": {"type": "string"},
                "time_range_minutes": {"type": "integer"},
                "time_range_natural": {"type": "string"},
            },
            "required": ["log_group"],
        },
    },
    {
        "name": "correlate_across_services",
        "description": "Query multiple service log groups and correlate errors by timestamp.",
        "input_schema": {
            "type": "object",
            "properties": {
                "service_names": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "time_range_minutes": {"type": "integer"},
                "time_range_natural": {"type": "string"},
            },
            "required": ["service_names"],
        },
    },
]


class AgentResult(BaseModel):
    """Compatible with orchestrator TaskResult.output shape."""

    status: str
    agent: str = "observability"
    message: str = ""
    output: dict[str, Any] = Field(default_factory=dict)


class ErrorSummary(BaseModel):
    log_group: str
    window_minutes: int
    total_events: int
    error_count: int
    warn_count: int
    fatal_count: int
    top_patterns: list[dict[str, Any]] = Field(default_factory=list)


class RequestMetrics(BaseModel):
    log_group: str
    window_minutes: int
    request_count: int
    error_rate_pct: float
    latency_p50_ms: float | None = None
    latency_p95_ms: float | None = None
    latency_p99_ms: float | None = None


class AnomalyReport(BaseModel):
    log_group: str
    current_error_count: int
    baseline_error_count: float
    spike_ratio: float
    alerted: bool = False


def time_window(
    *,
    minutes: int | None = None,
    natural: str | None = None,
) -> tuple[datetime, datetime]:
    """Resolve a lookback window from minutes and/or natural language."""
    end = datetime.now(timezone.utc)
    if natural:
        start, end = parse_natural_time_range(natural, end=end)
        return start, end
    lookback = minutes if minutes is not None else 60
    return end - timedelta(minutes=lookback), end


def parse_natural_time_range(
    text: str,
    *,
    end: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Translate phrases like 'last hour' or 'since 3pm' into UTC datetimes."""
    end = end or datetime.now(timezone.utc)
    lowered = text.strip().lower()

    if lowered in {"now", "current"}:
        return end - timedelta(minutes=5), end

    hour_match = re.search(r"last\s+(\d+)\s*hours?", lowered)
    if hour_match:
        hours = int(hour_match.group(1))
        return end - timedelta(hours=hours), end

    minute_match = re.search(r"last\s+(\d+)\s*minutes?", lowered)
    if minute_match:
        mins = int(minute_match.group(1))
        return end - timedelta(minutes=mins), end

    if "last hour" in lowered or lowered == "past hour":
        return end - timedelta(hours=1), end

    if "last 24" in lowered or "past day" in lowered or "last day" in lowered:
        return end - timedelta(hours=24), end

    if "last week" in lowered or "past week" in lowered:
        return end - timedelta(days=7), end

    since_match = re.search(
        r"since\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
        lowered,
    )
    if since_match:
        hour = int(since_match.group(1))
        minute = int(since_match.group(2) or 0)
        meridiem = since_match.group(3)
        if meridiem == "pm" and hour < 12:
            hour += 12
        if meridiem == "am" and hour == 12:
            hour = 0
        start = end.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if start > end:
            start -= timedelta(days=1)
        return start, end

    default_minutes = 60
    embedded = re.search(r"(\d+)\s*(?:m|min|minute|h|hr|hour)", lowered)
    if embedded:
        value = int(embedded.group(1))
        if "h" in embedded.group(0) or "hour" in embedded.group(0):
            return end - timedelta(hours=value), end
        return end - timedelta(minutes=value), end

    return end - timedelta(minutes=default_minutes), end


def build_insights_query(natural_language: str) -> str:
    """Translate natural language into a CloudWatch Logs Insights query string."""
    text = natural_language.strip()
    lowered = text.lower()

    if re.search(r"\b5xx\b|5\d{2}\s+error", lowered):
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /\\s5[0-9]{2}\\s/ or @message like /status[=:\\s\"]*5[0-9]{2}/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    if "4xx" in lowered:
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /\\s4[0-9]{2}\\s/ or @message like /status[=:\\s\"]*4[0-9]{2}/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    if any(word in lowered for word in ("error", "exception", "failed", "failure")):
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /(?i)(error|exception|failed|failure)/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    if "warn" in lowered:
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /(?i)warn/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    if "timeout" in lowered:
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /(?i)timeout/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    if "slow" in lowered or "latency" in lowered:
        return (
            "fields @timestamp, @message, @logStream\n"
            "| filter @message like /(?i)(latency|duration|request_time)/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )

    escaped = re.escape(text[:120])
    return (
        "fields @timestamp, @message, @logStream\n"
        f"| filter @message like /(?i){escaped}/\n"
        "| sort @timestamp desc\n"
        f"| limit {MAX_EVENTS}"
    )


def _fingerprint_message(message: str) -> str:
    normalized = MESSAGE_FINGERPRINT_RE.sub("<id>", message)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized[:200] if normalized else message[:200]


def _classify_level(message: str) -> str | None:
    match = ERROR_LEVEL_PATTERN.search(message)
    if not match:
        if '"level":"error"' in message.lower() or '"severity":"error"' in message.lower():
            return "ERROR"
        return None
    level = match.group(1).upper()
    if level in {"WARNING", "WARN"}:
        return "WARN"
    if level == "CRITICAL":
        return "FATAL"
    return level


def _events_to_summaries(events: list[LogEvent]) -> list[dict[str, Any]]:
    return [
        {
            "timestamp": e.timestamp.isoformat(),
            "message": e.message[:500],
            "log_stream": e.log_stream,
        }
        for e in events
    ]


def _service_to_log_group(service: str) -> str:
    service = service.strip().lstrip("/")
    if service.startswith("/aws/"):
        return service
    env_prefix = os.environ.get("OPS_LOG_GROUP_PREFIX", "/aws/lambda").rstrip("/")
    return f"{env_prefix}/{service}"


def _monitored_log_groups() -> list[str]:
    raw = os.environ.get("OPS_LOG_ANOMALY_GROUPS", "").strip()
    if raw:
        return [g.strip() for g in raw.split(",") if g.strip()]
    prefix = os.environ.get("OPS_LOG_GROUP_PREFIX", "/aws/lambda")
    return []


class LogAnalysisAgent:
    """CloudWatch Logs specialist using LLM tool use."""

    def __init__(
        self,
        *,
        llm_client: LLMClient | None = None,
        max_iterations: int = MAX_ITERATIONS,
    ) -> None:
        self._client = llm_client or get_llm_client()
        self._max_iterations = max_iterations

    async def run(self, task: dict[str, Any]) -> dict[str, Any]:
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
        log_group = params.get("log_group") or params.get("logGroup")
        time_natural = params.get("time_range") or params.get("time_range_natural")

        logger.info("log_analysis_agent_run", intent=intent, log_group=log_group)

        user_content = (
            f"Intent: {intent}\n"
            f"Parameters: {json.dumps({k: v for k, v in params.items()}, default=str)}\n"
        )
        if log_group:
            user_content += f"Preferred log group: {log_group}\n"
        if time_natural:
            user_content += f"Time range (natural language): {time_natural}\n"
        user_content += "Analyze logs per DevOps Agent observability workflow."

        try:
            final_text, tool_trace = await self._agentic_loop(user_content)
            return AgentResult(
                status="completed",
                message=final_text or "Log analysis complete.",
                output={"tool_trace": tool_trace, "intent": intent},
            )
        except Exception as exc:
            logger.exception("log_analysis_agent_failed", error=str(exc))
            return AgentResult(
                status="failed",
                message=str(exc),
                output={"error": str(exc)},
            )

    async def _agentic_loop(self, user_content: str) -> tuple[str, list[dict[str, Any]]]:
        return await run_tool_loop(
            self._client,
            system=SYSTEM_PROMPT,
            user_message=user_content,
            tools=TOOL_DEFINITIONS,
            dispatch=self._dispatch_tool,
            max_iterations=self._max_iterations,
            agent="observability_logs",
        )

    async def _dispatch_tool(self, name: str, inputs: dict[str, Any]) -> dict[str, Any]:
        handlers = {
            "query_cloudwatch_logs": self.query_cloudwatch_logs,
            "list_log_groups": self.list_log_groups,
            "search_logs_for_pattern": self.search_logs_for_pattern,
            "get_error_summary": self.get_error_summary,
            "get_request_metrics": self.get_request_metrics,
            "correlate_across_services": self.correlate_across_services,
        }
        handler = handlers.get(name)
        if handler is None:
            return {"error": f"Unknown tool: {name}"}

        try:
            result = await handler(**inputs)
            if hasattr(result, "model_dump"):
                return result.model_dump()
            return result if isinstance(result, dict) else {"result": result}
        except Exception as exc:
            logger.warning("log_tool_error", tool=name, error=str(exc))
            return {"error": str(exc)}

    async def query_cloudwatch_logs(
        self,
        log_group: str,
        query_string: str,
        time_range_minutes: int = 60,
        time_range_natural: str | None = None,
    ) -> dict[str, Any]:
        start, end = time_window(
            minutes=time_range_minutes,
            natural=time_range_natural,
        )
        events = await aws.query_logs(
            log_group,
            query_string,
            start,
            end,
            limit=MAX_EVENTS,
        )
        return {
            "log_group": log_group,
            "event_count": len(events),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "events": _events_to_summaries(events),
        }

    async def list_log_groups(self, prefix: str | None = None) -> dict[str, Any]:
        groups = await aws.get_log_groups(prefix)
        return {"count": len(groups), "log_groups": groups[:100]}

    async def search_logs_for_pattern(
        self,
        log_group: str,
        pattern: str,
        time_range_minutes: int = 60,
        time_range_natural: str | None = None,
    ) -> dict[str, Any]:
        safe_pattern = pattern.replace("/", "\\/")
        query = (
            "fields @timestamp, @message, @logStream\n"
            f"| filter @message like /{safe_pattern}/\n"
            "| sort @timestamp desc\n"
            f"| limit {MAX_EVENTS}"
        )
        return await self.query_cloudwatch_logs(
            log_group,
            query,
            time_range_minutes=time_range_minutes,
            time_range_natural=time_range_natural,
        )

    async def get_error_summary(
        self,
        log_group: str,
        time_range_minutes: int = 60,
        time_range_natural: str | None = None,
    ) -> dict[str, Any]:
        start, end = time_window(
            minutes=time_range_minutes,
            natural=time_range_natural,
        )
        query = (
            "fields @timestamp, @message\n"
            "| filter @message like /(?i)(error|exception|failed|warn|fatal)/\n"
            f"| limit {MAX_EVENTS}"
        )
        events = await aws.query_logs(log_group, query, start, end, limit=MAX_EVENTS)

        error_count = warn_count = fatal_count = 0
        pattern_counter: Counter[str] = Counter()

        for event in events:
            level = _classify_level(event.message)
            if level == "ERROR":
                error_count += 1
            elif level == "WARN":
                warn_count += 1
            elif level == "FATAL":
                fatal_count += 1
            elif level is None and re.search(r"(?i)error|exception", event.message):
                error_count += 1

            pattern_counter[_fingerprint_message(event.message)] += 1

        top_patterns = [
            {"pattern": pattern, "count": count}
            for pattern, count in pattern_counter.most_common(10)
        ]

        summary = ErrorSummary(
            log_group=log_group,
            window_minutes=time_range_minutes,
            total_events=len(events),
            error_count=error_count,
            warn_count=warn_count,
            fatal_count=fatal_count,
            top_patterns=top_patterns,
        )
        return summary.model_dump()

    async def get_request_metrics(
        self,
        log_group: str,
        time_range_minutes: int = 60,
        time_range_natural: str | None = None,
    ) -> dict[str, Any]:
        start, end = time_window(
            minutes=time_range_minutes,
            natural=time_range_natural,
        )
        query = (
            "fields @timestamp, @message\n"
            "| filter @message like /(?i)(GET|POST|PUT|PATCH|DELETE|HTTP|\\/api\\/)/\n"
            f"| limit {MAX_EVENTS}"
        )
        events = await aws.query_logs(log_group, query, start, end, limit=MAX_EVENTS)

        latencies: list[float] = []
        errors = 0
        total = 0

        for event in events:
            msg = event.message
            status_match = ACCESS_STATUS_RE.search(msg)
            latency_match = ACCESS_LATENCY_RE.search(msg)

            if status_match or latency_match or re.search(
                r"(?i)(GET|POST|PUT|PATCH|DELETE|HTTP)", msg
            ):
                total += 1

            if status_match and int(status_match.group(1)) >= 500:
                errors += 1
            elif re.search(r"(?i)\s5\d{2}\s", msg):
                errors += 1

            if latency_match:
                value = float(latency_match.group(1))
                if "s" in latency_match.group(0).lower() and "ms" not in latency_match.group(0).lower():
                    value *= 1000
                latencies.append(value)

        def percentile(values: list[float], pct: float) -> float | None:
            if not values:
                return None
            ordered = sorted(values)
            idx = min(len(ordered) - 1, int(len(ordered) * pct))
            return round(ordered[idx], 2)

        error_rate = (errors / total * 100.0) if total else 0.0

        metrics = RequestMetrics(
            log_group=log_group,
            window_minutes=time_range_minutes,
            request_count=total,
            error_rate_pct=round(error_rate, 2),
            latency_p50_ms=percentile(latencies, 0.50),
            latency_p95_ms=percentile(latencies, 0.95),
            latency_p99_ms=percentile(latencies, 0.99),
        )
        return metrics.model_dump()

    async def correlate_across_services(
        self,
        service_names: list[str],
        time_range_minutes: int = 30,
        time_range_natural: str | None = None,
    ) -> dict[str, Any]:
        start, end = time_window(
            minutes=time_range_minutes,
            natural=time_range_natural,
        )
        query = (
            "fields @timestamp, @message\n"
            "| filter @message like /(?i)(error|exception|failed|fatal)/\n"
            f"| limit {MAX_EVENTS}"
        )

        async def _fetch(service: str) -> tuple[str, list[LogEvent]]:
            log_group = _service_to_log_group(service)
            events = await aws.query_logs(log_group, query, start, end, limit=50)
            return service, events

        results = await asyncio.gather(
            *[_fetch(name) for name in service_names],
            return_exceptions=True,
        )

        errors_by_service: dict[str, list[dict[str, Any]]] = {}
        all_timestamps: list[tuple[datetime, str, str]] = []

        for item in results:
            if isinstance(item, Exception):
                continue
            service, events = item
            errors_by_service[service] = _events_to_summaries(events)
            for event in events:
                all_timestamps.append((event.timestamp, service, event.message[:120]))

        correlations: list[dict[str, Any]] = []
        all_timestamps.sort(key=lambda t: t[0])
        window = timedelta(seconds=30)

        for idx, (ts, service, msg) in enumerate(all_timestamps):
            peers = [
                {"service": other_svc, "message": other_msg, "delta_seconds": abs((other_ts - ts).total_seconds())}
                for other_ts, other_svc, other_msg in all_timestamps
                if other_svc != service and abs(other_ts - ts) <= window
            ]
            if peers:
                correlations.append(
                    {
                        "anchor_service": service,
                        "timestamp": ts.isoformat(),
                        "message": msg,
                        "correlated": peers[:5],
                    }
                )

        return {
            "window_minutes": time_range_minutes,
            "services": service_names,
            "errors_by_service": errors_by_service,
            "correlation_count": len(correlations),
            "correlations": correlations[:20],
        }


class LogAnomalyDetector:
    """Detects ERROR rate spikes vs baseline and notifies Slack."""

    def __init__(self, *, spike_multiplier: float = SPIKE_MULTIPLIER) -> None:
        self._spike_multiplier = spike_multiplier

    async def check_log_group(self, log_group: str) -> AnomalyReport | None:
        now = datetime.now(timezone.utc)
        current_start = now - timedelta(minutes=ANOMALY_CHECK_INTERVAL_MINUTES)
        baseline_start = now - timedelta(hours=1)
        baseline_end = current_start

        count_query = (
            "fields @message\n"
            "| filter @message like /(?i)(error|exception|failed|fatal)/\n"
            f"| limit {MAX_EVENTS}"
        )
        current_events = await aws.query_logs(
            log_group, count_query, current_start, now, limit=MAX_EVENTS
        )
        current_count = len(current_events)

        baseline_count_events = await aws.query_logs(
            log_group,
            count_query,
            baseline_start,
            baseline_end,
            limit=MAX_EVENTS,
        )
        baseline_minutes = max(
            1,
            int((baseline_end - baseline_start).total_seconds() / 60),
        )
        baseline_rate = len(baseline_count_events) / baseline_minutes
        current_rate = current_count / ANOMALY_CHECK_INTERVAL_MINUTES
        baseline_expected = baseline_rate * ANOMALY_CHECK_INTERVAL_MINUTES
        baseline_expected = max(baseline_expected, 1.0)

        spike_ratio = current_count / baseline_expected
        if spike_ratio < self._spike_multiplier:
            return AnomalyReport(
                log_group=log_group,
                current_error_count=current_count,
                baseline_error_count=round(baseline_expected, 2),
                spike_ratio=round(spike_ratio, 2),
                alerted=False,
            )

        channel = os.environ.get("OPS_SLACK_CHANNEL", "").strip()
        report = AnomalyReport(
            log_group=log_group,
            current_error_count=current_count,
            baseline_error_count=round(baseline_expected, 2),
            spike_ratio=round(spike_ratio, 2),
            alerted=bool(channel),
        )

        if channel:
            text = (
                f":warning: *Log error spike detected*\n"
                f"*Log group:* `{log_group}`\n"
                f"*Current errors ({ANOMALY_CHECK_INTERVAL_MINUTES}m):* {current_count}\n"
                f"*Baseline expected:* {baseline_expected:.1f}\n"
                f"*Spike ratio:* {spike_ratio:.1f}x (threshold {self._spike_multiplier}x)"
            )
            try:
                await slack.send_message(channel, text)
            except Exception:
                logger.exception("log_anomaly_slack_failed", log_group=log_group)

        return report

    async def run_scheduled_checks(self) -> list[AnomalyReport]:
        groups = _monitored_log_groups()
        if not groups:
            groups = await aws.get_log_groups(
                os.environ.get("OPS_LOG_GROUP_PREFIX"),
            )
            groups = groups[:5]

        reports: list[AnomalyReport] = []
        for log_group in groups:
            try:
                report = await self.check_log_group(log_group)
                if report:
                    reports.append(report)
                    if report.alerted:
                        logger.info(
                            "log_anomaly_alert_sent",
                            log_group=log_group,
                            spike_ratio=report.spike_ratio,
                        )
            except Exception:
                logger.exception("log_anomaly_check_failed", log_group=log_group)
        return reports


def schedule_log_anomaly_detection() -> AsyncIOScheduler:
    """Register periodic log anomaly checks (every 5 minutes)."""
    global _SCHEDULER
    if _SCHEDULER is not None and _SCHEDULER.running:
        logger.info("log_anomaly_scheduler_already_running")
        return _SCHEDULER

    detector = LogAnomalyDetector()
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        detector.run_scheduled_checks,
        trigger="interval",
        minutes=ANOMALY_CHECK_INTERVAL_MINUTES,
        id="log_anomaly_detection",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _SCHEDULER = scheduler
    logger.info(
        "log_anomaly_scheduler_started",
        interval_minutes=ANOMALY_CHECK_INTERVAL_MINUTES,
    )
    return scheduler
