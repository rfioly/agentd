"""Tenant-scoped task submission and lifecycle endpoints."""

import base64
import binascii
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from arq.connections import ArqRedis
from fastapi import APIRouter, HTTPException, Query
from redis.exceptions import RedisError
from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..core.trace import ensure_trace_id
from ..deps import CurrentTenant, Db, TaskQueue
from ..models import Event, Task, TaskStatus, ToolCall
from ..queue import CANCEL_TTL, cancel_key, enqueue_task, publish_event
from ..schemas import (
    EventOut,
    EventPage,
    TaskAccepted,
    TaskCreate,
    TaskDetail,
    TaskOut,
    TaskPage,
    ToolCallOut,
)
from ..task_state import change_status
from .limits import enforce_daily_quota, enforce_rate_limit

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])
log = get_logger(__name__)
RETRYABLE = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMEOUT})


async def _get_task(
    db: AsyncSession, tenant_id: UUID, task_id: UUID, *, lock: bool = False
) -> Task:
    query = select(Task).where(Task.tenant_id == tenant_id, Task.id == task_id)
    if lock:
        query = query.with_for_update()
    task = await db.scalar(query)
    if task is None:
        raise HTTPException(404, "Task not found")
    return task


async def _submit(queue: ArqRedis, task: Task) -> None:
    try:
        await enqueue_task(queue, task.id, task.attempts)
    except RedisError:
        # The worker reconciles committed pending rows with Redis on its next sweep.
        log.warning("task_enqueue_deferred", task_id=str(task.id), trace_id=task.trace_id)


def _encode_cursor(task: Task) -> str:
    created = task.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    raw = f"{created.isoformat()}|{task.id}".encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.b64decode(cursor, altchars=b"-_", validate=True).decode()
        timestamp, task_id = raw.split("|", 1)
        created = datetime.fromisoformat(timestamp)
        if created.utcoffset() is None:
            raise ValueError("missing timezone")
        return created.astimezone(UTC), UUID(task_id)
    except (ValueError, OverflowError, binascii.Error) as exc:
        raise HTTPException(422, "Invalid cursor") from exc


@router.post("", status_code=202)
async def create_task(
    body: TaskCreate, tenant: CurrentTenant, db: Db, queue: TaskQueue
) -> TaskAccepted:
    await enforce_rate_limit(queue, tenant)
    accepted_at = await enforce_daily_quota(db, tenant)
    task = Task(
        tenant_id=tenant.id,
        input=body.input,
        trace_id=ensure_trace_id(),
        created_at=accepted_at,
    )
    db.add(task)
    await db.flush()
    event = await change_status(db, task, TaskStatus.PENDING)
    await db.commit()
    await publish_event(queue, event)
    await _submit(queue, task)
    return TaskAccepted.model_validate(task)


@router.get("")
async def list_tasks(
    tenant: CurrentTenant,
    db: Db,
    status: Annotated[TaskStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=256)] = None,
) -> TaskPage:
    query = select(Task).where(Task.tenant_id == tenant.id)
    if status is not None:
        query = query.where(Task.status == status)
    if cursor is not None:
        created, task_id = _decode_cursor(cursor)
        query = query.where(tuple_(Task.created_at, Task.id) < (created, task_id))
    query = query.order_by(Task.created_at.desc(), Task.id.desc()).limit(limit + 1)
    rows = (await db.scalars(query)).all()
    page = rows[:limit]
    return TaskPage(
        items=[TaskOut.model_validate(task) for task in page],
        next_cursor=_encode_cursor(page[-1]) if len(rows) > limit else None,
    )


@router.get("/{task_id}")
async def task_detail(task_id: UUID, tenant: CurrentTenant, db: Db) -> TaskDetail:
    task = await _get_task(db, tenant.id, task_id)
    calls = await db.scalars(
        select(ToolCall).where(ToolCall.task_id == task.id).order_by(ToolCall.seq)
    )
    return TaskDetail(
        **TaskOut.model_validate(task).model_dump(),
        tool_calls=[ToolCallOut.model_validate(call) for call in calls],
    )


@router.get("/{task_id}/events")
async def list_task_events(
    task_id: UUID,
    tenant: CurrentTenant,
    db: Db,
    after_seq: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> EventPage:
    task = await _get_task(db, tenant.id, task_id)
    # PostgreSQL stores Event.seq as a signed 32-bit integer.
    lower_bound = min(after_seq, 2**31 - 1)
    query = (
        select(Event)
        .where(Event.task_id == task.id, Event.seq > lower_bound)
        .order_by(Event.seq.asc())
        .limit(limit + 1)
    )
    rows = (await db.scalars(query)).all()
    page = rows[:limit]
    return EventPage(
        items=[EventOut.model_validate(row) for row in page],
        next_after_seq=page[-1].seq if page else after_seq,
        has_more=len(rows) > limit,
    )


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: UUID, tenant: CurrentTenant, db: Db, queue: TaskQueue) -> TaskOut:
    task = await _get_task(db, tenant.id, task_id, lock=True)
    event: Event | None = None
    if task.status == TaskStatus.PENDING:
        event = await change_status(db, task, TaskStatus.CANCELLED)
    elif task.status == TaskStatus.RUNNING:
        try:
            await queue.set(cancel_key(task.id), "1", ex=CANCEL_TTL)
        except RedisError as exc:
            raise HTTPException(503, "Could not send cancellation") from exc
    elif task.status != TaskStatus.CANCELLED:
        raise HTTPException(409, "Task cannot be cancelled in its current state")
    await db.commit()
    if event is not None:
        await publish_event(queue, event)
    return TaskOut.model_validate(task)


@router.post("/{task_id}/retry")
async def retry_task(task_id: UUID, tenant: CurrentTenant, db: Db, queue: TaskQueue) -> TaskOut:
    task = await _get_task(db, tenant.id, task_id, lock=True)
    if task.status not in RETRYABLE or task.attempts >= task.max_attempts:
        raise HTTPException(409, "Task cannot be retried in its current state")
    # A prior running attempt may have left a cancellation flag.
    try:
        await queue.delete(cancel_key(task.id))
    except RedisError as exc:
        raise HTTPException(503, "Could not clear prior cancellation") from exc
    task.attempts += 1
    event = await change_status(db, task, TaskStatus.PENDING, reason="retry")
    await db.commit()
    await publish_event(queue, event)
    await _submit(queue, task)
    return TaskOut.model_validate(task)
