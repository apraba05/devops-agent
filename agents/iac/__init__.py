"""Infrastructure-as-code agent."""

from __future__ import annotations

from typing import Any

from agents.iac.agent import AgentResult, IaCAgent, PlanSummary

__all__ = [
    "AgentResult",
    "CostAnalyzer",
    "CostDelta",
    "CostReport",
    "DriftDetector",
    "DriftReport",
    "DriftedResource",
    "DriftSeverity",
    "IaCAgent",
    "PlanSummary",
    "schedule_drift_check",
]

_DRIFT_EXPORTS = frozenset(
    {
        "CostAnalyzer",
        "CostDelta",
        "CostReport",
        "DriftDetector",
        "DriftReport",
        "DriftedResource",
        "DriftSeverity",
        "schedule_drift_check",
    }
)


def __getattr__(name: str) -> Any:
    if name in _DRIFT_EXPORTS:
        from agents.iac import drift as drift_module

        return getattr(drift_module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
