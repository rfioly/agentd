"""State changes and their matching event, in the same database transaction."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Event, Task, TaskStatus


async def append_event(
    db: AsyncSession, task: Task, event_type: str, payload: dict[str, Any]
) -> Event:
    # After creation, callers hold the task row lock while allocating a sequence.
    latest = await db.scalar(select(func.max(Event.seq)).where(Event.task_id == task.id))
    event = Event(task_id=task.id, seq=(latest or 0) + 1, type=event_type, payload=payload)
    db.add(event)
    return event


async def change_status(
    db: AsyncSession,
    task: Task,
    status: TaskStatus,
    *,
    reason: str | None = None,
    now: datetime | None = None,
) -> Event:
    now = now if now is not None else datetime.now(UTC)
    task.status = status
    if status == TaskStatus.PENDING:
        task.started_at = task.finished_at = task.heartbeat_at = None
        task.output = task.error = None
    elif status == TaskStatus.RUNNING:
        task.started_at = task.heartbeat_at = now
    else:
        task.finished_at = now
    payload: dict[str, Any] = {"status": status.value, "attempts": task.attempts}
    if reason is not None:
        payload["reason"] = reason
    return await append_event(db, task, "status_changed", payload)
