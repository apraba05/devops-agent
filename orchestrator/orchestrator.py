"""Central orchestrator that routes tasks to specialized agents."""

from __future__ import annotations

import structlog
from pydantic import BaseModel

logger = structlog.get_logger(__name__)


class TaskRequest(BaseModel):
    """Incoming task from an interface."""

    task_type: str
    payload: dict
    source: str = "api"


class TaskResult(BaseModel):
    """Result returned after agent execution."""

    task_id: str
    status: str
    output: dict = {}


class Orchestrator:
    """Routes DevOps tasks to the appropriate specialized agent."""

    def __init__(self) -> None:
        self._agents: dict[str, object] = {}

    def register_agent(self, name: str, agent: object) -> None:
        self._agents[name] = agent
        logger.info("agent_registered", agent=name)

    async def dispatch(self, request: TaskRequest) -> TaskResult:
        """Route a task to the matching agent and return the result."""
        logger.info("dispatching_task", task_type=request.task_type, source=request.source)
        # TODO: resolve agent from task_type and invoke
        return TaskResult(task_id="stub", status="pending", output={})
