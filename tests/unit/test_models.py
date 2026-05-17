"""Smoke tests for ORM model metadata."""

from db.models import (
    AgentMemory,
    ApprovalRequest,
    AuditLog,
    Base,
    Runbook,
    Task,
)


def test_all_tables_registered() -> None:
    names = set(Base.metadata.tables.keys())
    assert names == {
        "tasks",
        "approval_requests",
        "audit_logs",
        "runbooks",
        "agent_memories",
    }


def test_task_columns() -> None:
    columns = {c.name for c in Task.__table__.columns}
    assert {
        "id",
        "created_at",
        "updated_at",
        "agent_type",
        "status",
        "intent",
        "payload",
        "result",
        "user_id",
        "channel_id",
    } <= columns
