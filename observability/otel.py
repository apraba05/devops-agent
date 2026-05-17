"""OpenTelemetry tracing, Prometheus metrics, and structured logging for DevOps Agent."""

from __future__ import annotations

import functools
import inspect
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any, ParamSpec, TypeVar

import structlog
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import Counter, Gauge, Histogram, start_http_server

P = ParamSpec("P")
R = TypeVar("R")

_SERVICE_NAME = "devops-agent"
_ENVIRONMENT = os.environ.get("ENVIRONMENT", "development")
_VERSION = os.environ.get("DEVOPS_AGENT_VERSION", "0.1.0")

tasks_total = Counter(
    "devops_agent_tasks_total",
    "Total agent tasks executed",
    ["agent_type", "status"],
)
task_duration_seconds = Histogram(
    "devops_agent_task_duration_seconds",
    "Agent task execution duration in seconds",
    ["agent_type"],
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)
llm_api_calls_total = Counter(
    "devops_agent_llm_api_calls_total",
    "Total LLM API calls",
    ["agent_type", "provider", "model"],
)
llm_tokens_used_total = Counter(
    "devops_agent_llm_tokens_used_total",
    "Total LLM tokens consumed",
    ["agent_type", "provider", "token_type"],
)
# Deprecated aliases kept for existing Grafana dashboards.
claude_api_calls_total = Counter(
    "devops_agent_claude_api_calls_total",
    "Total Claude API calls (deprecated; use devops_agent_llm_api_calls_total)",
    ["agent_type", "model"],
)
claude_tokens_used_total = Counter(
    "devops_agent_claude_tokens_used_total",
    "Total Claude tokens consumed (deprecated)",
    ["agent_type", "token_type"],
)
tool_calls_total = Counter(
    "devops_agent_tool_calls_total",
    "Total tool invocations",
    ["agent_type", "tool_name", "success"],
)
approval_requests_total = Counter(
    "devops_agent_approval_requests_total",
    "Human approval requests by outcome",
    ["outcome"],
)
active_incidents = Gauge(
    "devops_agent_active_incidents",
    "Number of active incidents being handled",
)

_initialized = False


def init_observability(service_name: str = _SERVICE_NAME) -> None:
    """Configure structlog, OpenTelemetry OTLP export, and Prometheus /metrics."""
    global _initialized, _SERVICE_NAME
    if _initialized:
        return

    _SERVICE_NAME = service_name
    _configure_structlog()
    _configure_tracing(service_name)

    prometheus_port = int(os.environ.get("PROMETHEUS_PORT", "9090"))
    if prometheus_port > 0:
        start_http_server(prometheus_port)

    _initialized = True
    get_logger(__name__).info(
        "observability_initialized",
        prometheus_port=prometheus_port if prometheus_port > 0 else None,
        otlp_endpoint=os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
    )


def _configure_structlog() -> None:
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
    ]
    if _ENVIRONMENT == "production":
        processors = shared_processors + [structlog.processors.JSONRenderer()]
    else:
        processors = shared_processors + [structlog.dev.ConsoleRenderer()]

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        service=_SERVICE_NAME,
        environment=_ENVIRONMENT,
        version=_VERSION,
    )


def _configure_tracing(service_name: str) -> None:
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return

    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": _VERSION,
            "deployment.environment": _ENVIRONMENT,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
    )
    trace.set_tracer_provider(provider)


def get_tracer(name: str = __name__) -> trace.Tracer:
    return trace.get_tracer(name)


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name).bind(
        service=_SERVICE_NAME,
        environment=_ENVIRONMENT,
        version=_VERSION,
    )


def log_task_event(task_id: str, event: str, **kwargs: Any) -> None:
    get_logger("devops-agent.tasks").info(event, task_id=task_id, **kwargs)


def log_llm_usage(
    agent: str,
    input_tokens: int,
    output_tokens: int,
    *,
    provider: str = "unknown",
    model: str = "unknown",
) -> None:
    llm_api_calls_total.labels(agent_type=agent, provider=provider, model=model).inc()
    if input_tokens:
        llm_tokens_used_total.labels(
            agent_type=agent, provider=provider, token_type="input"
        ).inc(input_tokens)
    if output_tokens:
        llm_tokens_used_total.labels(
            agent_type=agent, provider=provider, token_type="output"
        ).inc(output_tokens)
    if provider == "anthropic":
        claude_api_calls_total.labels(agent_type=agent, model=model).inc()
        if input_tokens:
            claude_tokens_used_total.labels(agent_type=agent, token_type="input").inc(
                input_tokens
            )
        if output_tokens:
            claude_tokens_used_total.labels(agent_type=agent, token_type="output").inc(
                output_tokens
            )
    get_logger("devops-agent.llm").info(
        "llm_usage",
        agent=agent,
        provider=provider,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


def log_claude_usage(
    agent: str,
    input_tokens: int,
    output_tokens: int,
    *,
    model: str = "unknown",
) -> None:
    """Backward-compatible wrapper; prefer log_llm_usage."""
    log_llm_usage(
        agent,
        input_tokens,
        output_tokens,
        provider="anthropic",
        model=model,
    )


def record_approval(outcome: str) -> None:
    approval_requests_total.labels(outcome=outcome).inc()


def set_active_incidents(count: int) -> None:
    active_incidents.set(count)


def trace_agent_call(agent_name: str) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Trace an agent call with OTel spans, task counters, and duration histogram."""

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                return await _run_traced_agent(fn, agent_name, args, kwargs)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            return _run_traced_agent_sync(fn, agent_name, args, kwargs)

        return sync_wrapper  # type: ignore[return-value]

    return decorator


async def _run_traced_agent(
    fn: Callable[P, Awaitable[R]],
    agent_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> R:
    tracer = get_tracer(__name__)
    start = time.perf_counter()
    status = "success"
    with tracer.start_as_current_span(f"agent.{agent_name}") as span:
        span.set_attribute("agent.type", agent_name)
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            status = "failure"
            span.record_exception(exc)
            raise
        finally:
            task_duration_seconds.labels(agent_type=agent_name).observe(
                time.perf_counter() - start
            )
            tasks_total.labels(agent_type=agent_name, status=status).inc()


def _run_traced_agent_sync(
    fn: Callable[P, R],
    agent_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> R:
    tracer = get_tracer(__name__)
    start = time.perf_counter()
    status = "success"
    with tracer.start_as_current_span(f"agent.{agent_name}") as span:
        span.set_attribute("agent.type", agent_name)
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            status = "failure"
            span.record_exception(exc)
            raise
        finally:
            task_duration_seconds.labels(agent_type=agent_name).observe(
                time.perf_counter() - start
            )
            tasks_total.labels(agent_type=agent_name, status=status).inc()


def count_tool_call(
    tool_name: str,
    *,
    agent_type: str = "unknown",
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Increment tool call counters on success or failure."""

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                try:
                    result = await fn(*args, **kwargs)
                except Exception:
                    tool_calls_total.labels(
                        agent_type=agent_type,
                        tool_name=tool_name,
                        success="false",
                    ).inc()
                    raise
                tool_calls_total.labels(
                    agent_type=agent_type,
                    tool_name=tool_name,
                    success="true",
                ).inc()
                return result

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(fn)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                result = fn(*args, **kwargs)
            except Exception:
                tool_calls_total.labels(
                    agent_type=agent_type,
                    tool_name=tool_name,
                    success="false",
                ).inc()
                raise
            tool_calls_total.labels(
                agent_type=agent_type,
                tool_name=tool_name,
                success="true",
            ).inc()
            return result

        return sync_wrapper  # type: ignore[return-value]

    return decorator
