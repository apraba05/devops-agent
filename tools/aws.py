"""Async AWS client wrapper for DevOps Agent (aioboto3 + Pydantic + structlog)."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timezone
from functools import wraps
from typing import Any, ParamSpec, TypeVar

import aioboto3
import structlog
from botocore.exceptions import ClientError
from pydantic import BaseModel, Field

logger = structlog.get_logger(__name__)

P = ParamSpec("P")
T = TypeVar("T")

THROTTLE_ERROR_CODES = frozenset(
    {
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "SlowDown",
        "ServiceUnavailable",
        "InternalError",
    }
)


# ---------------------------------------------------------------------------
# Pydantic return models
# ---------------------------------------------------------------------------


class LogEvent(BaseModel):
    timestamp: datetime
    message: str
    log_stream: str | None = None
    ingestion_time: datetime | None = None


class MetricDatapoint(BaseModel):
    timestamp: datetime
    average: float | None = None
    sum: float | None = None
    minimum: float | None = None
    maximum: float | None = None
    sample_count: float | None = None
    unit: str | None = None


class MetricData(BaseModel):
    namespace: str
    metric_name: str
    label: str | None = None
    datapoints: list[MetricDatapoint] = Field(default_factory=list)


class AnomalyBandPoint(BaseModel):
    timestamp: datetime
    value: float | None = None
    lower_band: float | None = None
    upper_band: float | None = None
    unit: str | None = None


class MetricAnomalyData(BaseModel):
    namespace: str
    metric_name: str
    dimensions: dict[str, str] = Field(default_factory=dict)
    sensitivity: float
    datapoints: list[AnomalyBandPoint] = Field(default_factory=list)
    is_anomalous: bool = False
    latest_value: float | None = None


class AlarmSummary(BaseModel):
    alarm_name: str
    state_value: str
    metric_name: str | None = None
    namespace: str | None = None
    description: str | None = None


class AlarmDetail(BaseModel):
    alarm_name: str
    arn: str | None = None
    state_value: str
    state_reason: str | None = None
    metric_name: str | None = None
    namespace: str | None = None
    threshold: float | None = None
    comparison_operator: str | None = None
    evaluation_periods: int | None = None
    period: int | None = None
    statistic: str | None = None
    dimensions: dict[str, str] = Field(default_factory=dict)


class InstanceSummary(BaseModel):
    instance_id: str
    state: str
    instance_type: str | None = None
    private_ip: str | None = None
    public_ip: str | None = None
    name: str | None = None
    availability_zone: str | None = None


class ForecastTimePeriod(BaseModel):
    start: date
    end: date
    mean_value: float


class CostForecast(BaseModel):
    total: float
    currency: str
    start: date
    end: date
    granularity: str
    periods: list[ForecastTimePeriod] = Field(default_factory=list)


class CostGroup(BaseModel):
    keys: list[str] = Field(default_factory=list)
    amount: float
    unit: str = "USD"


class CostUsageResult(BaseModel):
    start: date
    end: date
    granularity: str
    total: float
    currency: str
    by_service: list[CostGroup] = Field(default_factory=list)
    by_region: list[CostGroup] = Field(default_factory=list)
    by_tag: list[CostGroup] = Field(default_factory=list)


class CommandResult(BaseModel):
    command_id: str
    status: str
    stdout: str
    stderr: str
    instance_ids: list[str]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def is_mock_mode() -> bool:
    return os.environ.get("MOCK_AWS", "").strip().lower() in {"1", "true", "yes", "on"}


def _aws_session() -> aioboto3.Session:
    return aioboto3.Session(
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY"),
        region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
    )


def _to_epoch_ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _parse_aws_datetime(value: str | int | float | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # CloudWatch Logs Insights uses milliseconds
        if value > 1_000_000_000_000:
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def async_retry_on_throttle(
    *,
    max_attempts: int = 5,
    base_delay: float = 0.5,
    max_delay: float = 30.0,
) -> Callable[[Callable[P, Awaitable[T]]], Callable[P, Awaitable[T]]]:
    def decorator(func: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        @wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            last_error: ClientError | None = None
            for attempt in range(max_attempts):
                try:
                    return await func(*args, **kwargs)
                except ClientError as exc:
                    code = exc.response.get("Error", {}).get("Code", "")
                    if code not in THROTTLE_ERROR_CODES:
                        raise
                    last_error = exc
                    delay = min(max_delay, base_delay * (2**attempt))
                    logger.warning(
                        "aws_throttled",
                        operation=func.__name__,
                        attempt=attempt + 1,
                        max_attempts=max_attempts,
                        delay_seconds=delay,
                        error_code=code,
                    )
                    await asyncio.sleep(delay)
            assert last_error is not None
            raise last_error

        return wrapper

    return decorator


def _log_call(operation: str, **fields: Any) -> None:
    logger.info("aws_call", operation=operation, mock=is_mock_mode(), **fields)


# ---------------------------------------------------------------------------
# Mock fixtures
# ---------------------------------------------------------------------------


def _mock_log_events() -> list[LogEvent]:
    now = datetime.now(timezone.utc)
    return [
        LogEvent(
            timestamp=now,
            message='{"level":"ERROR","msg":"Connection timeout to upstream"}',
            log_stream="devops_agent/api/abc123",
        ),
        LogEvent(
            timestamp=now,
            message='{"level":"WARN","msg":"Retry attempt 2/3"}',
            log_stream="devops_agent/api/abc123",
        ),
    ]


def _mock_metric_data(
    namespace: str,
    metric_name: str,
    start_time: datetime,
    end_time: datetime,
) -> MetricData:
    midpoint = start_time + (end_time - start_time) / 2
    return MetricData(
        namespace=namespace,
        metric_name=metric_name,
        label=metric_name,
        datapoints=[
            MetricDatapoint(
                timestamp=midpoint,
                average=42.5,
                unit="Count",
            )
        ],
    )


# ---------------------------------------------------------------------------
# CloudWatch Logs
# ---------------------------------------------------------------------------


@async_retry_on_throttle()
async def _query_logs_real(
    log_group: str,
    query: str,
    start_time: datetime,
    end_time: datetime,
    limit: int,
) -> list[LogEvent]:
    session = _aws_session()
    async with session.client("logs") as client:
        started = await client.start_query(
            logGroupName=log_group,
            startTime=_to_epoch_ms(start_time),
            endTime=_to_epoch_ms(end_time),
            queryString=query,
            limit=limit,
        )
        query_id = started["queryId"]

        while True:
            result = await client.get_query_results(queryId=query_id)
            status = result.get("status", "")
            if status in {"Complete", "Failed", "Cancelled", "Timeout", "Unknown"}:
                break
            await asyncio.sleep(0.5)

        if result.get("status") != "Complete":
            logger.error(
                "logs_insights_query_failed",
                query_id=query_id,
                status=result.get("status"),
            )
            return []

        events: list[LogEvent] = []
        for row in result.get("results", [])[:limit]:
            fields = {item["field"]: item["value"] for item in row}
            ts = _parse_aws_datetime(fields.get("@timestamp"))
            if ts is None:
                continue
            events.append(
                LogEvent(
                    timestamp=ts,
                    message=fields.get("@message", ""),
                    log_stream=fields.get("@logStream"),
                )
            )
        return events


async def query_logs(
    log_group: str,
    query: str,
    start_time: datetime,
    end_time: datetime,
    limit: int = 100,
) -> list[LogEvent]:
    _log_call(
        "query_logs",
        log_group=log_group,
        start_time=start_time.isoformat(),
        end_time=end_time.isoformat(),
        limit=limit,
    )
    if is_mock_mode():
        return _mock_log_events()[:limit]
    return await _query_logs_real(log_group, query, start_time, end_time, limit)


@async_retry_on_throttle()
async def _get_log_groups_real(prefix: str | None) -> list[str]:
    session = _aws_session()
    groups: list[str] = []
    kwargs: dict[str, Any] = {}
    if prefix:
        kwargs["logGroupNamePrefix"] = prefix

    async with session.client("logs") as client:
        paginator = client.get_paginator("describe_log_groups")
        async for page in paginator.paginate(**kwargs):
            groups.extend(g["logGroupName"] for g in page.get("logGroups", []))
    return groups


async def get_log_groups(prefix: str | None = None) -> list[str]:
    _log_call("get_log_groups", prefix=prefix)
    if is_mock_mode():
        base = [
            "/aws/lambda/devops-agent-api",
            "/aws/ecs/opsagent-cluster",
            "/devops_agent/application",
        ]
        if prefix:
            return [g for g in base if g.startswith(prefix)]
        return base
    return await _get_log_groups_real(prefix)


@async_retry_on_throttle()
async def _get_metric_statistics_real(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    start_time: datetime,
    end_time: datetime,
    period: int,
    statistics: list[str],
) -> MetricData:
    session = _aws_session()
    dim_list = [{"Name": k, "Value": v} for k, v in dimensions.items()]

    async with session.client("cloudwatch") as client:
        response = await client.get_metric_statistics(
            Namespace=namespace,
            MetricName=metric_name,
            Dimensions=dim_list,
            StartTime=start_time,
            EndTime=end_time,
            Period=period,
            Statistics=statistics,
        )

    datapoints: list[MetricDatapoint] = []
    for dp in response.get("Datapoints", []):
        datapoints.append(
            MetricDatapoint(
                timestamp=dp["Timestamp"],
                average=dp.get("Average"),
                sum=dp.get("Sum"),
                minimum=dp.get("Minimum"),
                maximum=dp.get("Maximum"),
                sample_count=dp.get("SampleCount"),
                unit=dp.get("Unit"),
            )
        )
    datapoints.sort(key=lambda d: d.timestamp)

    return MetricData(
        namespace=namespace,
        metric_name=metric_name,
        label=response.get("Label"),
        datapoints=datapoints,
    )


async def get_metric_statistics(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    start_time: datetime,
    end_time: datetime,
    period: int,
    statistics: list[str],
) -> MetricData:
    _log_call(
        "get_metric_statistics",
        namespace=namespace,
        metric_name=metric_name,
        period=period,
        statistics=statistics,
    )
    if is_mock_mode():
        return _mock_metric_data(namespace, metric_name, start_time, end_time)
    return await _get_metric_statistics_real(
        namespace,
        metric_name,
        dimensions,
        start_time,
        end_time,
        period,
        statistics,
    )


_SENSITIVITY_STD_MULTIPLIER = {
    "low": 3.0,
    "medium": 2.0,
    "high": 1.5,
}


def _anomaly_std_multiplier(sensitivity: str) -> float:
    return _SENSITIVITY_STD_MULTIPLIER.get(sensitivity.strip().lower(), 2.0)


def _mock_anomaly_band(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    start_time: datetime,
    end_time: datetime,
    *,
    sensitivity: str,
) -> MetricAnomalyData:
    metric = _mock_metric_data(namespace, metric_name, start_time, end_time)
    multiplier = _anomaly_std_multiplier(sensitivity)
    values = [dp.average for dp in metric.datapoints if dp.average is not None]
    center = values[0] if values else 42.5
    spread = max(center * 0.15, 1.0)
    lower = center - spread * multiplier
    upper = center + spread * multiplier
    latest = center * 1.35
    points = [
        AnomalyBandPoint(
            timestamp=dp.timestamp,
            value=dp.average,
            lower_band=lower,
            upper_band=upper,
            unit=dp.unit,
        )
        for dp in metric.datapoints
    ]
    return MetricAnomalyData(
        namespace=namespace,
        metric_name=metric_name,
        dimensions=dimensions,
        sensitivity=multiplier,
        datapoints=points,
        is_anomalous=latest > upper or latest < lower,
        latest_value=latest,
    )


@async_retry_on_throttle()
async def _get_metric_anomaly_band_real(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    start_time: datetime,
    end_time: datetime,
    period: int,
    *,
    sensitivity: str,
) -> MetricAnomalyData:
    session = _aws_session()
    dim_list = [{"Name": k, "Value": v} for k, v in dimensions.items()]
    std_multiplier = _anomaly_std_multiplier(sensitivity)

    metric_query = {
        "Id": "m1",
        "MetricStat": {
            "Metric": {
                "Namespace": namespace,
                "MetricName": metric_name,
                "Dimensions": dim_list,
            },
            "Period": period,
            "Stat": "Average",
        },
        "ReturnData": True,
    }
    band_query = {
        "Id": "ad1",
        "Expression": f"ANOMALY_DETECTION_BAND(m1, {std_multiplier})",
        "Label": f"{metric_name} (expected)",
        "ReturnData": True,
    }

    async with session.client("cloudwatch") as client:
        response = await client.get_metric_data(
            MetricDataQueries=[metric_query, band_query],
            StartTime=start_time,
            EndTime=end_time,
            ScanBy="TimestampAscending",
        )

    series: dict[str, dict[datetime, float | None]] = {}
    for result in response.get("MetricDataResults", []):
        series[result["Id"]] = {}
        for ts, val in zip(
            result.get("Timestamps", []),
            result.get("Values", []),
            strict=False,
        ):
            series[result["Id"]][ts] = float(val) if val is not None else None

    metric_points = series.get("m1", {})
    band_points = series.get("ad1", {})
    timestamps = sorted(set(metric_points) | set(band_points))

    datapoints: list[AnomalyBandPoint] = []
    latest_value: float | None = None
    is_anomalous = False

    for ts in timestamps:
        value = metric_points.get(ts)
        band = band_points.get(ts)
        lower = upper = None
        if band is not None and value is not None:
            # CloudWatch returns the band midpoint; approximate bounds from multiplier.
            spread = abs(value - band) if value != band else max(abs(band) * 0.1, 1.0)
            lower = band - spread
            upper = band + spread
            if value > upper or value < lower:
                is_anomalous = True
        datapoints.append(
            AnomalyBandPoint(
                timestamp=ts,
                value=value,
                lower_band=lower,
                upper_band=upper,
            )
        )
        if value is not None:
            latest_value = value

    return MetricAnomalyData(
        namespace=namespace,
        metric_name=metric_name,
        dimensions=dimensions,
        sensitivity=std_multiplier,
        datapoints=datapoints,
        is_anomalous=is_anomalous,
        latest_value=latest_value,
    )


async def get_metric_anomaly_band(
    namespace: str,
    metric_name: str,
    dimensions: dict[str, str],
    start_time: datetime,
    end_time: datetime,
    period: int,
    *,
    sensitivity: str = "medium",
) -> MetricAnomalyData:
    """Fetch metric values with CloudWatch anomaly detection band when available."""
    _log_call(
        "get_metric_anomaly_band",
        namespace=namespace,
        metric_name=metric_name,
        period=period,
        sensitivity=sensitivity,
    )
    if is_mock_mode():
        return _mock_anomaly_band(
            namespace,
            metric_name,
            dimensions,
            start_time,
            end_time,
            sensitivity=sensitivity,
        )
    return await _get_metric_anomaly_band_real(
        namespace,
        metric_name,
        dimensions,
        start_time,
        end_time,
        period,
        sensitivity=sensitivity,
    )


# ---------------------------------------------------------------------------
# CloudWatch Alarms
# ---------------------------------------------------------------------------


@async_retry_on_throttle()
async def _list_alarms_real(state_filter: str | None) -> list[AlarmSummary]:
    session = _aws_session()
    kwargs: dict[str, Any] = {}
    if state_filter:
        kwargs["StateValue"] = state_filter

    async with session.client("cloudwatch") as client:
        response = await client.describe_alarms(**kwargs)

    alarms: list[AlarmSummary] = []
    for alarm in response.get("MetricAlarms", []):
        alarms.append(
            AlarmSummary(
                alarm_name=alarm["AlarmName"],
                state_value=alarm.get("StateValue", "UNKNOWN"),
                metric_name=alarm.get("MetricName"),
                namespace=alarm.get("Namespace"),
                description=alarm.get("AlarmDescription"),
            )
        )
    return alarms


async def list_alarms(state_filter: str | None = None) -> list[AlarmSummary]:
    _log_call("list_alarms", state_filter=state_filter)
    if is_mock_mode():
        alarms = [
            AlarmSummary(
                alarm_name="opsagent-high-error-rate",
                state_value="ALARM",
                metric_name="Errors",
                namespace="AWS/Lambda",
                description="Error rate exceeded 5% for 5 minutes",
            ),
            AlarmSummary(
                alarm_name="opsagent-cpu-utilization",
                state_value="OK",
                metric_name="CPUUtilization",
                namespace="AWS/EC2",
            ),
        ]
        if state_filter:
            return [a for a in alarms if a.state_value == state_filter]
        return alarms
    return await _list_alarms_real(state_filter)


@async_retry_on_throttle()
async def _describe_alarm_real(alarm_name: str) -> AlarmDetail:
    session = _aws_session()
    async with session.client("cloudwatch") as client:
        response = await client.describe_alarms(AlarmNames=[alarm_name])

    alarms = response.get("MetricAlarms", [])
    if not alarms:
        raise ValueError(f"Alarm not found: {alarm_name}")

    alarm = alarms[0]
    dimensions = {d["Name"]: d["Value"] for d in alarm.get("Dimensions", [])}
    return AlarmDetail(
        alarm_name=alarm["AlarmName"],
        arn=alarm.get("AlarmArn"),
        state_value=alarm.get("StateValue", "UNKNOWN"),
        state_reason=alarm.get("StateReason"),
        metric_name=alarm.get("MetricName"),
        namespace=alarm.get("Namespace"),
        threshold=alarm.get("Threshold"),
        comparison_operator=alarm.get("ComparisonOperator"),
        evaluation_periods=alarm.get("EvaluationPeriods"),
        period=alarm.get("Period"),
        statistic=alarm.get("Statistic"),
        dimensions=dimensions,
    )


async def describe_alarm(alarm_name: str) -> AlarmDetail:
    _log_call("describe_alarm", alarm_name=alarm_name)
    if is_mock_mode():
        return AlarmDetail(
            alarm_name=alarm_name,
            arn=f"arn:aws:cloudwatch:us-east-1:123456789012:alarm:{alarm_name}",
            state_value="ALARM",
            state_reason="Threshold crossed: 12 errors > 10",
            metric_name="Errors",
            namespace="AWS/Lambda",
            threshold=10.0,
            comparison_operator="GreaterThanThreshold",
            evaluation_periods=2,
            period=300,
            statistic="Sum",
            dimensions={"FunctionName": "devops-agent-api"},
        )
    return await _describe_alarm_real(alarm_name)


# ---------------------------------------------------------------------------
# EC2 / Cost Explorer
# ---------------------------------------------------------------------------


@async_retry_on_throttle()
async def _list_running_instances_real(
    filters: dict[str, list[str]] | None,
) -> list[InstanceSummary]:
    session = _aws_session()
    ec2_filters: list[dict[str, Any]] = [{"Name": "instance-state-name", "Values": ["running"]}]
    if filters:
        for name, values in filters.items():
            ec2_filters.append({"Name": name, "Values": values})

    instances: list[InstanceSummary] = []
    async with session.client("ec2") as client:
        paginator = client.get_paginator("describe_instances")
        async for page in paginator.paginate(Filters=ec2_filters):
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    name = None
                    for tag in inst.get("Tags", []):
                        if tag.get("Key") == "Name":
                            name = tag.get("Value")
                            break
                    instances.append(
                        InstanceSummary(
                            instance_id=inst["InstanceId"],
                            state=inst.get("State", {}).get("Name", "unknown"),
                            instance_type=inst.get("InstanceType"),
                            private_ip=inst.get("PrivateIpAddress"),
                            public_ip=inst.get("PublicIpAddress"),
                            name=name,
                            availability_zone=inst.get("Placement", {}).get(
                                "AvailabilityZone"
                            ),
                        )
                    )
    return instances


async def list_running_instances(
    filters: dict[str, list[str]] | None = None,
) -> list[InstanceSummary]:
    _log_call("list_running_instances", filters=filters)
    if is_mock_mode():
        return [
            InstanceSummary(
                instance_id="i-0abc123def4567890",
                state="running",
                instance_type="t3.medium",
                private_ip="10.0.1.42",
                name="opsagent-worker-1",
                availability_zone="us-east-1a",
            ),
            InstanceSummary(
                instance_id="i-0fed987cba6543210",
                state="running",
                instance_type="t3.small",
                private_ip="10.0.2.15",
                name="opsagent-worker-2",
                availability_zone="us-east-1b",
            ),
        ]
    return await _list_running_instances_real(filters)


@async_retry_on_throttle()
async def _get_cost_forecast_real(
    start: date,
    end: date,
    granularity: str,
) -> CostForecast:
    session = _aws_session()
    async with session.client("ce") as client:
        response = await client.get_cost_forecast(
            TimePeriod={
                "Start": start.isoformat(),
                "End": end.isoformat(),
            },
            Metric="UNBLENDED_COST",
            Granularity=granularity,
        )

    total = float(response.get("Total", {}).get("Amount", 0))
    currency = response.get("Total", {}).get("Unit", "USD")
    periods: list[ForecastTimePeriod] = []
    for item in response.get("ForecastResultsByTime", []):
        period = item.get("TimePeriod", {})
        mean = float(item.get("MeanValue", 0))
        periods.append(
            ForecastTimePeriod(
                start=date.fromisoformat(period["Start"]),
                end=date.fromisoformat(period["End"]),
                mean_value=mean,
            )
        )

    return CostForecast(
        total=total,
        currency=currency,
        start=start,
        end=end,
        granularity=granularity,
        periods=periods,
    )


async def get_cost_forecast(
    start: date,
    end: date,
    granularity: str = "MONTHLY",
) -> CostForecast:
    _log_call("get_cost_forecast", start=str(start), end=str(end), granularity=granularity)
    if is_mock_mode():
        return CostForecast(
            total=1247.83,
            currency="USD",
            start=start,
            end=end,
            granularity=granularity,
            periods=[
                ForecastTimePeriod(
                    start=start,
                    end=end,
                    mean_value=415.94,
                )
            ],
        )
    return await _get_cost_forecast_real(start, end, granularity)


def _sum_cost_groups(results: list[dict[str, Any]]) -> tuple[float, str]:
    total = 0.0
    unit = "USD"
    for result in results:
        for group in result.get("Groups", []):
            metrics = group.get("Metrics", {})
            cost = metrics.get("UnblendedCost", {})
            amount = float(cost.get("Amount", 0))
            unit = cost.get("Unit", unit)
            total += amount
    return total, unit


def _groups_from_results(
    results: list[dict[str, Any]],
) -> list[CostGroup]:
    aggregated: dict[tuple[str, ...], tuple[float, str]] = {}
    for result in results:
        for group in result.get("Groups", []):
            keys = tuple(group.get("Keys", []))
            metrics = group.get("Metrics", {})
            cost = metrics.get("UnblendedCost", {})
            amount = float(cost.get("Amount", 0))
            unit = cost.get("Unit", "USD")
            prev_amount, prev_unit = aggregated.get(keys, (0.0, unit))
            aggregated[keys] = (prev_amount + amount, prev_unit or unit)

    return [
        CostGroup(keys=list(keys), amount=amount, unit=unit)
        for keys, (amount, unit) in sorted(
            aggregated.items(), key=lambda item: item[1][0], reverse=True
        )
    ]


@async_retry_on_throttle()
async def _get_cost_and_usage_real(
    start: date,
    end: date,
    *,
    granularity: str = "DAILY",
) -> CostUsageResult:
    session = _aws_session()
    time_period = {"Start": start.isoformat(), "End": end.isoformat()}
    metric = "UnblendedCost"

    async with session.client("ce") as client:
        by_service = await client.get_cost_and_usage(
            TimePeriod=time_period,
            Granularity=granularity,
            Metrics=[metric],
            GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}],
        )
        by_region = await client.get_cost_and_usage(
            TimePeriod=time_period,
            Granularity=granularity,
            Metrics=[metric],
            GroupBy=[{"Type": "DIMENSION", "Key": "REGION"}],
        )
        by_tag = await client.get_cost_and_usage(
            TimePeriod=time_period,
            Granularity=granularity,
            Metrics=[metric],
            GroupBy=[{"Type": "TAG", "Key": "Environment"}],
        )

    service_results = by_service.get("ResultsByTime", [])
    total, currency = _sum_cost_groups(service_results)

    return CostUsageResult(
        start=start,
        end=end,
        granularity=granularity,
        total=total,
        currency=currency,
        by_service=_groups_from_results(service_results),
        by_region=_groups_from_results(by_region.get("ResultsByTime", [])),
        by_tag=_groups_from_results(by_tag.get("ResultsByTime", [])),
    )


async def get_cost_and_usage(
    start: date,
    end: date,
    *,
    granularity: str = "DAILY",
) -> CostUsageResult:
    _log_call(
        "get_cost_and_usage",
        start=str(start),
        end=str(end),
        granularity=granularity,
    )
    if is_mock_mode():
        return CostUsageResult(
            start=start,
            end=end,
            granularity=granularity,
            total=892.45,
            currency="USD",
            by_service=[
                CostGroup(keys=["Amazon Elastic Compute Cloud - Compute"], amount=412.20),
                CostGroup(keys=["Amazon Relational Database Service"], amount=198.55),
                CostGroup(keys=["Amazon Simple Storage Service"], amount=87.30),
                CostGroup(keys=["AWS Lambda"], amount=54.10),
                CostGroup(keys=["Amazon CloudWatch"], amount=41.25),
                CostGroup(keys=["Amazon EC2 Container Service"], amount=38.05),
            ],
            by_region=[
                CostGroup(keys=["us-east-1"], amount=620.10),
                CostGroup(keys=["us-west-2"], amount=272.35),
            ],
            by_tag=[
                CostGroup(keys=["Environment$production"], amount=710.00),
                CostGroup(keys=["Environment$staging"], amount=182.45),
            ],
        )
    return await _get_cost_and_usage_real(start, end, granularity=granularity)


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------


@async_retry_on_throttle()
async def _upload_file_real(bucket: str, key: str, content: str) -> bool:
    session = _aws_session()
    async with session.client("s3") as client:
        await client.put_object(
            Bucket=bucket,
            Key=key,
            Body=content.encode("utf-8"),
        )
    return True


async def upload_file(bucket: str, key: str, content: str) -> bool:
    _log_call("upload_file", bucket=bucket, key=key, size_bytes=len(content))
    if is_mock_mode():
        logger.info("mock_s3_upload", bucket=bucket, key=key)
        return True
    return await _upload_file_real(bucket, key, content)


@async_retry_on_throttle()
async def _download_file_real(bucket: str, key: str) -> str:
    session = _aws_session()
    async with session.client("s3") as client:
        response = await client.get_object(Bucket=bucket, Key=key)
        body = await response["Body"].read()
    return body.decode("utf-8")


async def download_file(bucket: str, key: str) -> str:
    _log_call("download_file", bucket=bucket, key=key)
    if is_mock_mode():
        return '{"status":"ok","source":"mock"}'
    return await _download_file_real(bucket, key)


@async_retry_on_throttle()
async def _list_objects_real(bucket: str, prefix: str) -> list[str]:
    session = _aws_session()
    keys: list[str] = []
    async with session.client("s3") as client:
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            keys.extend(obj["Key"] for obj in page.get("Contents", []))
    return keys


async def list_objects(bucket: str, prefix: str) -> list[str]:
    _log_call("list_objects", bucket=bucket, prefix=prefix)
    if is_mock_mode():
        return [
            f"{prefix}runbooks/default.yaml",
            f"{prefix}artifacts/build-42.tar.gz",
            f"{prefix}state/terraform.tfstate",
        ]
    return await _list_objects_real(bucket, prefix)


# ---------------------------------------------------------------------------
# SSM
# ---------------------------------------------------------------------------


@async_retry_on_throttle()
async def _run_command_real(
    instance_ids: list[str],
    commands: list[str],
    timeout: int,
) -> CommandResult:
    session = _aws_session()
    async with session.client("ssm") as client:
        sent = await client.send_command(
            InstanceIds=instance_ids,
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": commands},
            TimeoutSeconds=timeout,
        )
        command_id = sent["Command"]["CommandId"]

        deadline = time.monotonic() + timeout
        status = "InProgress"
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []

        while time.monotonic() < deadline:
            invocations = await client.list_command_invocations(
                CommandId=command_id,
                Details=True,
            )
            inv_list = invocations.get("CommandInvocations", [])
            if not inv_list:
                await asyncio.sleep(1)
                continue

            statuses = {inv.get("Status") for inv in inv_list}
            if statuses <= {"Success", "Failed", "Cancelled", "TimedOut"}:
                status = "Failed" if "Failed" in statuses else "Success"
                for inv in inv_list:
                    for plugin in inv.get("CommandPlugins", []):
                        stdout_parts.append(plugin.get("Output", ""))
                        stderr_parts.append(plugin.get("StandardErrorContent", ""))
                break
            await asyncio.sleep(1)
        else:
            status = "TimedOut"

    return CommandResult(
        command_id=command_id,
        status=status,
        stdout="\n".join(stdout_parts).strip(),
        stderr="\n".join(stderr_parts).strip(),
        instance_ids=instance_ids,
    )


async def run_command(
    instance_ids: list[str],
    commands: list[str],
    timeout: int = 60,
) -> CommandResult:
    _log_call(
        "run_command",
        instance_ids=instance_ids,
        command_count=len(commands),
        timeout=timeout,
    )
    if is_mock_mode():
        return CommandResult(
            command_id="cmd-mock-abc123",
            status="Success",
            stdout="ok\n",
            stderr="",
            instance_ids=instance_ids,
        )
    return await _run_command_real(instance_ids, commands, timeout)


@async_retry_on_throttle()
async def _get_parameter_real(name: str) -> str:
    session = _aws_session()
    async with session.client("ssm") as client:
        response = await client.get_parameter(Name=name, WithDecryption=True)
    return response["Parameter"]["Value"]


async def get_parameter(name: str) -> str:
    _log_call("get_parameter", name=name)
    if is_mock_mode():
        return f"mock-value-for-{name}"
    return await _get_parameter_real(name)


# ---------------------------------------------------------------------------
# ECS / ASG / ElastiCache / SQS / CloudWatch (incident runbooks)
# ---------------------------------------------------------------------------


class EcsTaskRestartResult(BaseModel):
    cluster: str
    service: str
    stopped_tasks: list[str] = Field(default_factory=list)
    status: str


class AsgCapacityResult(BaseModel):
    asg_name: str
    previous_desired: int
    new_desired: int
    status: str


class ElastiCacheFlushResult(BaseModel):
    replication_group_id: str
    status: str


class SqsPurgeResult(BaseModel):
    queue_url: str
    status: str


class AlarmActionResult(BaseModel):
    alarm_name: str
    actions_enabled: bool
    status: str


class AcmCertificateSummary(BaseModel):
    arn: str
    domain_name: str
    status: str
    not_after: datetime | None = None
    days_until_expiry: int | None = None


@async_retry_on_throttle()
async def _restart_ecs_task_real(
    cluster: str,
    service: str,
    task_arn: str | None,
) -> EcsTaskRestartResult:
    session = _aws_session()
    stopped: list[str] = []
    async with session.client("ecs") as client:
        if task_arn:
            tasks = [task_arn]
        else:
            listed = await client.list_tasks(cluster=cluster, serviceName=service)
            tasks = listed.get("taskArns", [])[:1]
        for arn in tasks:
            await client.stop_task(cluster=cluster, task=arn, reason="DevOps Agent runbook restart")
            stopped.append(arn)
    return EcsTaskRestartResult(
        cluster=cluster,
        service=service,
        stopped_tasks=stopped,
        status="Success" if stopped else "NoTasksFound",
    )


async def restart_ecs_task(
    cluster: str,
    service: str,
    task_arn: str | None = None,
) -> EcsTaskRestartResult:
    _log_call("restart_ecs_task", cluster=cluster, service=service, task_arn=task_arn)
    if is_mock_mode():
        return EcsTaskRestartResult(
            cluster=cluster,
            service=service,
            stopped_tasks=[f"arn:aws:ecs:us-east-1:123456789012:task/{cluster}/mock-task"],
            status="Success",
        )
    return await _restart_ecs_task_real(cluster, service, task_arn)


@async_retry_on_throttle()
async def _set_asg_desired_real(asg_name: str, desired: int) -> AsgCapacityResult:
    session = _aws_session()
    async with session.client("autoscaling") as client:
        current = await client.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])
        groups = current.get("AutoScalingGroups", [])
        previous = groups[0].get("DesiredCapacity", 0) if groups else 0
        await client.set_desired_capacity(
            AutoScalingGroupName=asg_name,
            DesiredCapacity=desired,
        )
    return AsgCapacityResult(
        asg_name=asg_name,
        previous_desired=previous,
        new_desired=desired,
        status="Success",
    )


async def set_asg_desired_capacity(asg_name: str, desired: int) -> AsgCapacityResult:
    _log_call("set_asg_desired_capacity", asg_name=asg_name, desired=desired)
    if is_mock_mode():
        return AsgCapacityResult(
            asg_name=asg_name,
            previous_desired=2,
            new_desired=desired,
            status="Success",
        )
    return await _set_asg_desired_real(asg_name, desired)


@async_retry_on_throttle()
async def _flush_elasticache_real(replication_group_id: str) -> ElastiCacheFlushResult:
    session = _aws_session()
    async with session.client("elasticache") as client:
        await client.reboot_cache_cluster(
            CacheClusterId=replication_group_id,
            CacheNodeIdsToReboot=["0001"],
        )
    return ElastiCacheFlushResult(
        replication_group_id=replication_group_id,
        status="Success",
    )


async def flush_elasticache(replication_group_id: str) -> ElastiCacheFlushResult:
    _log_call("flush_elasticache", replication_group_id=replication_group_id)
    if is_mock_mode():
        return ElastiCacheFlushResult(
            replication_group_id=replication_group_id,
            status="Success",
        )
    return await _flush_elasticache_real(replication_group_id)


@async_retry_on_throttle()
async def _purge_sqs_queue_real(queue_url: str) -> SqsPurgeResult:
    session = _aws_session()
    async with session.client("sqs") as client:
        await client.purge_queue(QueueUrl=queue_url)
    return SqsPurgeResult(queue_url=queue_url, status="Success")


async def purge_sqs_queue(queue_url: str) -> SqsPurgeResult:
    _log_call("purge_sqs_queue", queue_url=queue_url)
    if is_mock_mode():
        return SqsPurgeResult(queue_url=queue_url, status="Success")
    return await _purge_sqs_queue_real(queue_url)


@async_retry_on_throttle()
async def _disable_alarm_actions_real(
    alarm_name: str,
    *,
    actions_enabled: bool,
) -> AlarmActionResult:
    session = _aws_session()
    async with session.client("cloudwatch") as client:
        await client.disable_alarm_actions(AlarmNames=[alarm_name])
    return AlarmActionResult(
        alarm_name=alarm_name,
        actions_enabled=actions_enabled,
        status="Success",
    )


async def disable_alarm_actions(alarm_name: str) -> AlarmActionResult:
    _log_call("disable_alarm_actions", alarm_name=alarm_name)
    if is_mock_mode():
        return AlarmActionResult(
            alarm_name=alarm_name,
            actions_enabled=False,
            status="Success",
        )
    return await _disable_alarm_actions_real(alarm_name, actions_enabled=False)


@async_retry_on_throttle()
async def _list_acm_certificates_expiring_real(
    days: int,
) -> list[AcmCertificateSummary]:
    session = _aws_session()
    certs: list[AcmCertificateSummary] = []
    now = datetime.now(timezone.utc)

    async with session.client("acm") as client:
        paginator = client.get_paginator("list_certificates")
        async for page in paginator.paginate(CertificateStatuses=["ISSUED", "PENDING_VALIDATION"]):
            for summary in page.get("CertificateSummaryList", []):
                arn = summary["CertificateArn"]
                detail = await client.describe_certificate(CertificateArn=arn)
                cert = detail.get("Certificate", {})
                not_after = cert.get("NotAfter")
                if not_after is None:
                    continue
                if not_after.tzinfo is None:
                    not_after = not_after.replace(tzinfo=timezone.utc)
                delta_days = (not_after - now).days
                if delta_days <= days:
                    certs.append(
                        AcmCertificateSummary(
                            arn=arn,
                            domain_name=cert.get("DomainName", ""),
                            status=cert.get("Status", "UNKNOWN"),
                            not_after=not_after,
                            days_until_expiry=delta_days,
                        )
                    )
    return certs


async def list_acm_certificates_expiring(days: int = 30) -> list[AcmCertificateSummary]:
    _log_call("list_acm_certificates_expiring", days=days)
    if is_mock_mode():
        soon = datetime.now(timezone.utc).replace(day=1)  # placeholder
        return [
            AcmCertificateSummary(
                arn="arn:aws:acm:us-east-1:123456789012:certificate/mock-1",
                domain_name="api.example.com",
                status="ISSUED",
                not_after=soon,
                days_until_expiry=14,
            )
        ]
    return await _list_acm_certificates_expiring_real(days)


# ---------------------------------------------------------------------------
# Remediation stubs (ECS / ASG / ElastiCache / SQS)
# ---------------------------------------------------------------------------


class RemediationResult(BaseModel):
    action: str
    status: str
    resource: str
    details: dict[str, Any] = Field(default_factory=dict)


async def restart_ecs_service(cluster: str, service: str) -> RemediationResult:
    """Force new deployment on an ECS service (stub in mock mode)."""
    _log_call("restart_ecs_service", cluster=cluster, service=service)
    resource = f"{cluster}/{service}"
    if is_mock_mode():
        return RemediationResult(
            action="restart_ecs_service",
            status="success",
            resource=resource,
            details={"deployment_id": "ecs-mock-deploy-1"},
        )
    session = _aws_session()
    async with session.client("ecs") as client:
        response = await client.update_service(
            cluster=cluster,
            service=service,
            forceNewDeployment=True,
        )
    deployment = (response.get("service") or {}).get("deployments", [{}])[0]
    return RemediationResult(
        action="restart_ecs_service",
        status="success",
        resource=resource,
        details={"deployment_id": deployment.get("id", "")},
    )


async def scale_asg(asg_name: str, desired_capacity: int) -> RemediationResult:
    """Set Auto Scaling Group desired capacity."""
    _log_call("scale_asg", asg_name=asg_name, desired_capacity=desired_capacity)
    if is_mock_mode():
        return RemediationResult(
            action="scale_asg",
            status="success",
            resource=asg_name,
            details={"desired_capacity": desired_capacity},
        )
    session = _aws_session()
    async with session.client("autoscaling") as client:
        await client.set_desired_capacity(
            AutoScalingGroupName=asg_name,
            DesiredCapacity=desired_capacity,
        )
    return RemediationResult(
        action="scale_asg",
        status="success",
        resource=asg_name,
        details={"desired_capacity": desired_capacity},
    )


async def flush_cache(cluster_id: str) -> RemediationResult:
    """Flush ElastiCache replication group (stub)."""
    _log_call("flush_cache", cluster_id=cluster_id)
    if is_mock_mode():
        return RemediationResult(
            action="flush_cache",
            status="success",
            resource=cluster_id,
            details={"flushed": True},
        )
    return RemediationResult(
        action="flush_cache",
        status="skipped",
        resource=cluster_id,
        details={"reason": "ElastiCache flush not configured in this environment"},
    )


async def purge_queue(queue_url: str) -> RemediationResult:
    """Purge an SQS queue."""
    _log_call("purge_queue", queue_url=queue_url)
    if is_mock_mode():
        return RemediationResult(
            action="purge_queue",
            status="success",
            resource=queue_url,
            details={"purged": True},
        )
    session = _aws_session()
    async with session.client("sqs") as client:
        await client.purge_queue(QueueUrl=queue_url)
    return RemediationResult(
        action="purge_queue",
        status="success",
        resource=queue_url,
        details={"purged": True},
    )
