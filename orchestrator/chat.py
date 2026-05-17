"""Shared chat pipeline for API and CLI."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import structlog
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import TaskStatus
from db.repository import TaskRepository
from observability.metrics import AGENT_LATENCY_SECONDS, TASKS_COMPLETED
from orchestrator.memory import SessionMemory
from orchestrator.router import IntentRouter

logger = structlog.get_logger(__name__)


class ChatResult(BaseModel):
    response: str
    task_id: uuid.UUID
    requires_approval: bool = False
    intent_type: str = ""
    agent: str = ""


def format_response_for_user(output: dict[str, Any]) -> str:
    """Turn agent JSON into readable text for terminal or Slack."""
    if not output:
        return "Done (no details returned)."

    for key in ("message", "summary", "response", "text"):
        value = output.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    status = output.get("status")
    if status == "awaiting_approval":
        plan = output.get("plan_summary") or output.get("plan")
        if plan:
            return f"⏳ Approval needed before proceeding.\n\n{plan}"
        return "⏳ This action needs your approval before DevOps Agent can continue."

    if status == "stub":
        return (
            f"Routed to **{output.get('agent', 'agent')}** "
            f"(stub mode — connect integrations for live results)."
        )

    return json.dumps(output, indent=2, default=str)


async def process_user_message(
    *,
    message: str,
    session_id: str,
    user_id: str,
    db_session: AsyncSession,
    memory: SessionMemory | None = None,
) -> ChatResult:
    """Classify intent, run the agent, and return a user-facing response."""
    mem = memory or SessionMemory()
    own_memory = memory is None

    try:
        prior = await mem.get_context(session_id)
        context: dict[str, Any] = {
            "user_id": user_id,
            "messages": [m.model_dump() for m in prior],
        }

        router = IntentRouter(db_session)
        intent = router.parse_intent(message, context)

        task_repo = TaskRepository(db_session)
        task = await task_repo.create(
            agent_type=intent.agent,
            intent=intent.type,
            payload={
                "message": message,
                "extracted_params": intent.extracted_params,
                "confidence": intent.confidence,
            },
            user_id=user_id,
            channel_id=session_id,
            status=(
                TaskStatus.AWAITING_APPROVAL
                if intent.requires_approval
                else TaskStatus.RUNNING
            ),
        )

        await mem.add_message(session_id, "user", message)

        if intent.requires_approval:
            response_text = (
                f"⏳ Approval required for `{intent.type}`.\n"
                f"Task ID: {task.id}\n"
                f"Approve in Slack or your approval workflow before apply/deploy."
            )
            await mem.add_message(session_id, "assistant", response_text)
            return ChatResult(
                response=response_text,
                task_id=task.id,
                requires_approval=True,
                intent_type=intent.type,
                agent=intent.agent.value,
            )

        start = time.perf_counter()
        result = await router.route(intent, task)
        AGENT_LATENCY_SECONDS.labels(agent_type=intent.agent.value).observe(
            time.perf_counter() - start
        )
        TASKS_COMPLETED.labels(agent_type=intent.agent.value, status="completed").inc()

        response_text = format_response_for_user(result.output)
        await mem.add_message(session_id, "assistant", response_text)

        return ChatResult(
            response=response_text,
            task_id=task.id,
            requires_approval=result.requires_approval,
            intent_type=intent.type,
            agent=intent.agent.value,
        )
    finally:
        if own_memory:
            await mem.close()
