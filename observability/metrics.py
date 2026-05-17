"""Prometheus metrics exposition for the API (re-exports from otel)."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from observability import otel

TASKS_COMPLETED = otel.tasks_total
AGENT_LATENCY_SECONDS = otel.task_duration_seconds
TOOL_CALLS = otel.tool_calls_total


def metrics_content_type() -> str:
    return CONTENT_TYPE_LATEST


def render_metrics() -> bytes:
    return generate_latest()
