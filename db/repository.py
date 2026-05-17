"""Async repositories for Task and AuditLog persistence."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import AgentType, ApprovalRequest, AuditLog, Runbook, Task, TaskStatus


class TaskRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        agent_type: AgentType,
        intent: str,
        payload: dict[str, Any],
        user_id: str,
        channel_id: str,
        status: TaskStatus = TaskStatus.PENDING,
    ) -> Task:
        task = Task(
            agent_type=agent_type,
            status=status,
            intent=intent,
            payload=payload,
            user_id=user_id,
            channel_id=channel_id,
        )
        self._session.add(task)
        await self._session.flush()
        await self._session.refresh(task)
        return task

    async def get_by_id(self, task_id: uuid.UUID) -> Task | None:
        return await self._session.get(Task, task_id)

    async def list_by_user(
        self,
        user_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        stmt = (
            select(Task)
            .where(Task.user_id == user_id)
            .order_by(Task.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_recent(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        agent_type: AgentType | None = None,
    ) -> list[Task]:
        stmt = select(Task).order_by(Task.created_at.desc()).limit(limit).offset(offset)
        if agent_type is not None:
            stmt = stmt.where(Task.agent_type == agent_type)
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_by_status(
        self,
        status: TaskStatus,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[Task]:
        stmt = (
            select(Task)
            .where(Task.status == status)
            .order_by(Task.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def update_status(self, task: Task, status: TaskStatus) -> Task:
        task.status = status
        task.updated_at = datetime.now(timezone.utc)
        await self._session.flush()
        await self._session.refresh(task)
        return task

    async def update_result(
        self,
        task: Task,
        *,
        result: dict[str, Any] | None,
        status: TaskStatus | None = None,
    ) -> Task:
        task.result = result
        if status is not None:
            task.status = status
        task.updated_at = datetime.now(timezone.utc)
        await self._session.flush()
        await self._session.refresh(task)
        return task

    async def delete(self, task: Task) -> None:
        await self._session.delete(task)
        await self._session.flush()


class ApprovalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, task_id: uuid.UUID) -> ApprovalRequest:
        approval = ApprovalRequest(task_id=task_id)
        self._session.add(approval)
        await self._session.flush()
        await self._session.refresh(approval)
        return approval

    async def get_by_id(self, approval_id: uuid.UUID) -> ApprovalRequest | None:
        return await self._session.get(ApprovalRequest, approval_id)

    async def get_pending_for_task(self, task_id: uuid.UUID) -> ApprovalRequest | None:
        stmt = (
            select(ApprovalRequest)
            .where(
                ApprovalRequest.task_id == task_id,
                ApprovalRequest.approved.is_(None),
                ApprovalRequest.responded_at.is_(None),
            )
            .order_by(ApprovalRequest.requested_at.desc())
            .limit(1)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def mark_responded(
        self,
        approval: ApprovalRequest,
        *,
        approved: bool,
        approved_by: str,
        reason: str | None = None,
    ) -> ApprovalRequest:
        approval.approved = approved
        approval.approved_by = approved_by
        approval.reason = reason
        approval.responded_at = datetime.now(timezone.utc)
        await self._session.flush()
        await self._session.refresh(approval)
        return approval

    async def mark_expired(self, approval: ApprovalRequest) -> ApprovalRequest:
        approval.approved = False
        approval.reason = "expired"
        approval.responded_at = datetime.now(timezone.utc)
        await self._session.flush()
        await self._session.refresh(approval)
        return approval


class RunbookRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        name: str,
        agent_type: AgentType,
        trigger_patterns: list[str],
        steps: list[dict[str, Any]],
    ) -> Runbook:
        runbook = Runbook(
            name=name,
            agent_type=agent_type,
            trigger_patterns=trigger_patterns,
            steps=steps,
        )
        self._session.add(runbook)
        await self._session.flush()
        await self._session.refresh(runbook)
        return runbook

    async def get_by_name(self, name: str) -> Runbook | None:
        stmt = select(Runbook).where(Runbook.name == name)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_by_agent_type(self, agent_type: AgentType) -> list[Runbook]:
        stmt = (
            select(Runbook)
            .where(Runbook.agent_type == agent_type)
            .order_by(Runbook.name)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def count_by_agent_type(self, agent_type: AgentType) -> int:
        stmt = select(Runbook).where(Runbook.agent_type == agent_type)
        result = await self._session.execute(stmt)
        return len(list(result.scalars().all()))


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        action: str,
        actor: str,
        task_id: uuid.UUID | None = None,
        metadata: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ) -> AuditLog:
        entry = AuditLog(
            action=action,
            actor=actor,
            task_id=task_id,
            metadata_=metadata or {},
        )
        if timestamp is not None:
            entry.timestamp = timestamp
        self._session.add(entry)
        await self._session.flush()
        await self._session.refresh(entry)
        return entry

    async def get_by_id(self, log_id: uuid.UUID) -> AuditLog | None:
        return await self._session.get(AuditLog, log_id)

    async def list_by_task(
        self,
        task_id: uuid.UUID,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        stmt = (
            select(AuditLog)
            .where(AuditLog.task_id == task_id)
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_by_actor(
        self,
        actor: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        stmt = (
            select(AuditLog)
            .where(AuditLog.actor == actor)
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())

    async def list_recent(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        stmt = (
            select(AuditLog)
            .order_by(AuditLog.timestamp.desc())
            .limit(limit)
            .offset(offset)
        )
        result = await self._session.execute(stmt)
        return list(result.scalars().all())
