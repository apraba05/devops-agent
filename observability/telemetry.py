"""OpenTelemetry tracing and structlog configuration (delegates to otel)."""

from __future__ import annotations

from observability.otel import (
    get_logger,
    get_tracer,
    init_observability,
    log_claude_usage,
    log_llm_usage,
    log_task_event,
)


def setup_telemetry(service_name: str = "devops-agent") -> None:
    """Configure structlog, OpenTelemetry, and Prometheus metrics."""
    init_observability(service_name=service_name)


__all__ = [
    "get_logger",
    "get_tracer",
    "init_observability",
    "log_claude_usage",
    "log_llm_usage",
    "log_task_event",
    "setup_telemetry",
]
