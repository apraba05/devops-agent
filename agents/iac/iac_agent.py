"""Backward-compatible re-export of the IaC agent implementation."""

from agents.iac.agent import AgentResult, IaCAgent, PlanSummary

__all__ = ["AgentResult", "IaCAgent", "PlanSummary"]
