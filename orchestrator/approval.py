"""Human-in-the-loop approval gate for DevOps Agent tasks."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis
import structlog
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import ApprovalRequest, Task, TaskStatus
from db.repository import ApprovalRepository, TaskRepository
from db.session import get_session_factory
import tools.slack as slack

logger = structlog.get_logger(__name__)

APPROVE_ACTION_IDS = frozenset({"approve_task", "devops_agent_approve"})
REJECT_ACTION_IDS = frozenset({"reject_task", "devops_agent_reject"})
APPROVAL_REDIS_PREFIX = "approval:"
APPROVAL_META_PREFIX = "approval_meta:"
APPROVAL_REDIS_TTL_SECONDS = 600
POLL_INTERVAL_SECONDS = 2


class ApprovalResult(BaseModel):
    approved: bool
    approved_by: str = ""
    reason: str = ""


def _redis_url() -> str:
    url = os.environ.get("REDIS_URL", "").strip()
    if not url:
        raise RuntimeError("REDIS_URL environment variable is not set")
    return url


def _approval_key(approval_id: str) -> str:
    return f"{APPROVAL_REDIS_PREFIX}{approval_id}"


def _approval_meta_key(approval_id: str) -> str:
    return f"{APPROVAL_META_PREFIX}{approval_id}"


def _format_resources(details: dict[str, Any]) -> str:
    resources = details.get("resources") or []
    change_count = details.get("change_count")
    if not resources and change_count is None:
        return "_No resource changes listed._"

    lines: list[str] = []
    if resources:
        for resource in resources[:20]:
            lines.append(f"• `{resource}`")
        if len(resources) > 20:
            lines.append(f"_…and {len(resources) - 20} more_")
    if change_count is not None:
        lines.append(f"*Total changes:* {change_count}")
    return "\n".join(lines)


def _format_impact(details: dict[str, Any]) -> str:
    parts: list[str] = []
    if summary := details.get("action_summary"):
        parts.append(f"*Agent will:* {summary}")
    if resources_changed := details.get("resources_changed"):
        parts.append(f"*Resources affected:* {resources_changed}")
    if cost_delta := details.get("cost_delta"):
        parts.append(f"*Estimated cost delta:* {cost_delta}")
    if not parts:
        parts.append("_Review the plan below before approving._")
    return "\n".join(parts)


def _format_plan_diff(details: dict[str, Any]) -> str | None:
    plan_diff = details.get("plan_diff")
    if not plan_diff:
        return None
    if isinstance(plan_diff, str):
        text = plan_diff.strip()
    else:
        text = json.dumps(plan_diff, indent=2)
    if len(text) > 2800:
        text = text[:2800] + "\n… _(truncated)_"
    return f"*Plan diff*\n```\n{text}\n```"


def build_pending_blocks(
    *,
    task_id: str,
    summary: str,
    details: dict[str, Any],
    requester: str,
    environment: str,
    requested_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Block Kit message with Approve / Reject actions."""
    ts_label = (
        requested_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if requested_at
        else datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    )
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"⚠️ Approval required — {summary[:120]}",
                "emoji": True,
            },
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": _format_impact(details)},
        },
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": _format_resources(details)},
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"*Requester:* <@{requester}>"
                        if requester.startswith("U")
                        else f"*Requester:* {requester}"
                    ),
                },
                {"type": "mrkdwn", "text": f"*Requested:* {ts_label}"},
                {"type": "mrkdwn", "text": f"*Environment:* `{environment}`"},
            ],
        },
    ]

    plan_section = _format_plan_diff(details)
    if plan_section:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": plan_section}})

    blocks.append(
        {
            "type": "actions",
            "block_id": f"approval_{task_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Approve", "emoji": True},
                    "style": "primary",
                    "action_id": "approve_task",
                    "value": task_id,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Reject", "emoji": True},
                    "style": "danger",
                    "action_id": "reject_task",
                    "value": task_id,
                },
            ],
        }
    )
    return blocks


def build_decided_blocks(
    *,
    task_id: str,
    summary: str,
    details: dict[str, Any],
    requester: str,
    environment: str,
    approved: bool,
    decided_by: str,
    reason: str | None,
    requested_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Block Kit after a decision — buttons replaced by status bar."""
    blocks = build_pending_blocks(
        task_id=task_id,
        summary=summary,
        details=details,
        requester=requester,
        environment=environment,
        requested_at=requested_at,
    )
    blocks = [b for b in blocks if b.get("type") != "actions"]

    status_emoji = "✅" if approved else "❌"
    status_label = "Approved" if approved else "Rejected"
    actor = f"<@{decided_by}>" if decided_by.startswith("U") else decided_by
    status_text = f"{status_emoji} *{status_label}* by {actor}"
    if reason:
        status_text += f" — {reason}"

    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": status_text},
        }
    )
    return blocks


class ApprovalGate:
    """Coordinates DB persistence, Slack UI, and Redis polling for approvals."""

    def __init__(
        self,
        session: AsyncSession | None = None,
        *,
        redis_client: aioredis.Redis | None = None,
    ) -> None:
        self._session = session
        self._redis = redis_client
        self._owned_redis = redis_client is None

    async def _get_redis(self) -> aioredis.Redis:
        if self._redis is None:
            self._redis = aioredis.from_url(_redis_url(), decode_responses=True)
        return self._redis

    async def request_approval(
        self,
        task: Task,
        summary: str,
        details: dict[str, Any],
        channel_id: str,
    ) -> ApprovalRequest:
        """Persist a pending approval and post a Slack Block Kit message."""
        if self._session is not None:
            return await self._persist_and_notify(
                self._session, task, summary, details, channel_id
            )

        async with get_session_factory()() as session:
            approval = await self._persist_and_notify(
                session, task, summary, details, channel_id
            )
            await session.commit()
            return approval

    async def _persist_and_notify(
        self,
        session: AsyncSession,
        task: Task,
        summary: str,
        details: dict[str, Any],
        channel_id: str,
    ) -> ApprovalRequest:
        approval_repo = ApprovalRepository(session)
        task_repo = TaskRepository(session)

        approval = await approval_repo.create(task_id=task.id)
        await task_repo.update_status(task, TaskStatus.AWAITING_APPROVAL)

        environment = str(details.get("environment") or task.payload.get("environment", "unknown"))
        requester = str(details.get("requester") or task.user_id)
        task_id_str = str(task.id)
        approval_id_str = str(approval.id)

        blocks = build_pending_blocks(
            task_id=task_id_str,
            summary=summary,
            details=details,
            requester=requester,
            environment=environment,
            requested_at=approval.requested_at,
        )
        fallback = f"Approval required for task {task_id_str}: {summary}"

        message = await slack.send_approval_request(
            channel_id,
            text=fallback,
            blocks=blocks,
            task_id=task_id_str,
        )

        redis_client = await self._get_redis()
        meta = {
            "channel": channel_id,
            "ts": message.ts,
            "summary": summary,
            "details": details,
            "task_id": task_id_str,
            "requester": requester,
            "environment": environment,
        }
        await redis_client.set(
            _approval_meta_key(approval_id_str),
            json.dumps(meta),
            ex=APPROVAL_REDIS_TTL_SECONDS,
        )

        logger.info(
            "approval_requested",
            approval_id=approval_id_str,
            task_id=task_id_str,
            channel=channel_id,
        )
        return approval

    async def wait_for_approval(
        self,
        approval_id: str,
        timeout_seconds: int = 300,
    ) -> ApprovalResult:
        """Poll Redis until the Slack handler records a decision or timeout."""
        redis_client = await self._get_redis()
        key = _approval_key(approval_id)
        elapsed = 0.0

        while elapsed < timeout_seconds:
            value = await redis_client.get(key)
            if value == "approved":
                return await self._result_from_db(approval_id, expected_approved=True)
            if value == "rejected":
                return await self._result_from_db(approval_id, expected_approved=False)

            await asyncio.sleep(POLL_INTERVAL_SECONDS)
            elapsed += POLL_INTERVAL_SECONDS

        logger.warning("approval_timeout", approval_id=approval_id, timeout_seconds=timeout_seconds)
        await self._expire_approval(approval_id)
        return ApprovalResult(
            approved=False,
            approved_by="",
            reason="Approval request timed out",
        )

    async def _result_from_db(
        self,
        approval_id: str,
        *,
        expected_approved: bool,
    ) -> ApprovalResult:
        approval_uuid = uuid.UUID(approval_id)
        if self._session is not None:
            repo = ApprovalRepository(self._session)
            approval = await repo.get_by_id(approval_uuid)
        else:
            async with get_session_factory()() as session:
                repo = ApprovalRepository(session)
                approval = await repo.get_by_id(approval_uuid)

        if approval is None:
            return ApprovalResult(
                approved=expected_approved,
                approved_by="",
                reason="Approval record not found",
            )

        return ApprovalResult(
            approved=bool(approval.approved),
            approved_by=approval.approved_by or "",
            reason=approval.reason or "",
        )

    async def _expire_approval(self, approval_id: str) -> None:
        approval_uuid = uuid.UUID(approval_id)

        async def _mark(session: AsyncSession) -> None:
            repo = ApprovalRepository(session)
            approval = await repo.get_by_id(approval_uuid)
            if approval is None or approval.responded_at is not None:
                return
            await repo.mark_expired(approval)
            task = await TaskRepository(session).get_by_id(approval.task_id)
            if task is not None:
                await TaskRepository(session).update_status(task, TaskStatus.REJECTED)

        if self._session is not None:
            await _mark(self._session)
        else:
            async with get_session_factory()() as session:
                await _mark(session)
                await session.commit()

    async def handle_slack_action(self, payload: dict[str, Any]) -> None:
        """Process Approve / Reject button clicks from Slack Bolt."""
        actions = payload.get("actions") or []
        if not actions:
            logger.warning("slack_action_missing_actions")
            return

        action = actions[0]
        action_id = action.get("action_id", "")
        task_id_str = action.get("value", "")
        user = payload.get("user") or {}
        user_id = user.get("id", "unknown")
        channel = (payload.get("channel") or {}).get("id", "")
        message_ts = (payload.get("message") or {}).get("ts", "")

        if action_id in APPROVE_ACTION_IDS:
            approved = True
        elif action_id in REJECT_ACTION_IDS:
            approved = False
        else:
            logger.warning("slack_action_unknown", action_id=action_id)
            return

        try:
            task_uuid = uuid.UUID(task_id_str)
        except ValueError:
            logger.error("slack_action_invalid_task_id", task_id=task_id_str)
            return

        owns_session = self._session is None
        session = self._session
        if owns_session:
            session = get_session_factory()()

        assert session is not None
        try:
            approval_repo = ApprovalRepository(session)
            task_repo = TaskRepository(session)

            approval = await approval_repo.get_pending_for_task(task_uuid)
            if approval is None:
                logger.warning("slack_action_no_pending_approval", task_id=task_id_str)
                return

            approval_id_str = str(approval.id)
            reason = "Approved via Slack" if approved else "Rejected via Slack"
            await approval_repo.mark_responded(
                approval,
                approved=approved,
                approved_by=user_id,
                reason=reason,
            )

            task = await task_repo.get_by_id(task_uuid)
            if task is not None:
                new_status = TaskStatus.APPROVED if approved else TaskStatus.REJECTED
                await task_repo.update_status(task, new_status)

            redis_client = await self._get_redis()
            await redis_client.set(
                _approval_key(approval_id_str),
                "approved" if approved else "rejected",
                ex=APPROVAL_REDIS_TTL_SECONDS,
            )

            meta_raw = await redis_client.get(_approval_meta_key(approval_id_str))
            meta: dict[str, Any] = json.loads(meta_raw) if meta_raw else {}
            summary = meta.get("summary", task.intent if task else "DevOps Agent task")
            details = meta.get("details") or {}
            requester = meta.get("requester", task.user_id if task else "unknown")
            environment = meta.get("environment", "unknown")
            channel_id = meta.get("channel") or channel
            ts = meta.get("ts") or message_ts

            decided_blocks = build_decided_blocks(
                task_id=task_id_str,
                summary=summary,
                details=details,
                requester=requester,
                environment=environment,
                approved=approved,
                decided_by=user_id,
                reason=reason,
                requested_at=approval.requested_at,
            )
            status_word = "approved" if approved else "rejected"
            await slack.update_message(
                channel_id,
                ts,
                text=f"Task {task_id_str} {status_word} by <@{user_id}>",
                blocks=decided_blocks,
            )

            outcome = (
                f":white_check_mark: Task `{task_id_str}` was *approved* by <@{user_id}>."
                if approved
                else f":x: Task `{task_id_str}` was *rejected* by <@{user_id}>."
            )
            await slack.send_message(channel_id, outcome)

            if owns_session:
                await session.commit()

            logger.info(
                "approval_decided",
                approval_id=approval_id_str,
                task_id=task_id_str,
                approved=approved,
                user_id=user_id,
            )
        except Exception:
            if owns_session:
                await session.rollback()
            raise
        finally:
            if owns_session:
                await session.close()

    async def close(self) -> None:
        if self._owned_redis and self._redis is not None:
            await self._redis.aclose()
            self._redis = None
