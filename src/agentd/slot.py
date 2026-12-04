"""Acquire, renew, and release the PostgreSQL leases for task execution."""

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import case, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from .core.constants import STALE_AFTER
from .models import Task, TaskSlot, Tenant


def _live_condition(cutoff: datetime) -> ColumnElement[bool]:
    return func.coalesce(TaskSlot.heartbeat_at, TaskSlot.acquired_at) > cutoff


def _slot_identity(task_id: UUID, attempt: int, started_at: datetime | None) -> ColumnElement[bool]:
    identity = (TaskSlot.task_id == task_id) & (TaskSlot.attempt == attempt)
    if started_at is not None:
        # Stage 3 may recover a run without incrementing the attempt number.
        identity = identity & (TaskSlot.acquired_at == started_at)
    return identity


async def slot_is_live(db: AsyncSession, task_id: UUID, *, cutoff: datetime | None = None) -> bool:
    cutoff = cutoff if cutoff is not None else datetime.now(UTC) - STALE_AFTER
    query = select(TaskSlot.task_id).where(TaskSlot.task_id == task_id, _live_condition(cutoff))
    return await db.scalar(query) is not None


async def count_live_slots(
    db: AsyncSession, tenant_id: UUID, *, cutoff: datetime | None = None
) -> int:
    cutoff = cutoff if cutoff is not None else datetime.now(UTC) - STALE_AFTER
    query = select(func.count(TaskSlot.task_id)).where(
        TaskSlot.tenant_id == tenant_id, _live_condition(cutoff)
    )
    return int(await db.scalar(query) or 0)


async def count_all_live_slots(db: AsyncSession, *, cutoff: datetime | None = None) -> int:
    """Count active slots across tenants in a single query."""
    cutoff = cutoff if cutoff is not None else datetime.now(UTC) - STALE_AFTER
    query = select(func.count(TaskSlot.task_id)).where(_live_condition(cutoff))
    return int(await db.scalar(query) or 0)


async def try_acquire_slot(
    db: AsyncSession,
    task: Task,
    limit: int | None = None,
    *,
    started_at: datetime | None = None,
) -> bool:
    return await _reserve_slot(db, task, limit, started_at, new_run=False) is not None


async def acquire_execution_slot(db: AsyncSession, task: Task) -> datetime | None:
    """Reserve a slot and return its fresh execution token."""
    return await _reserve_slot(db, task, None, None, new_run=True)


async def _reserve_slot(
    db: AsyncSession,
    task: Task,
    limit: int | None,
    started_at: datetime | None,
    *,
    new_run: bool,
) -> datetime | None:
    # The tenant row serializes admissions across workers.
    configured_limit = await db.scalar(
        select(Tenant.quota_concurrent).where(Tenant.id == task.tenant_id).with_for_update()
    )
    if configured_limit is None:
        return None
    limit = configured_limit if limit is None else limit

    now = datetime.now(UTC)
    cutoff = now - STALE_AFTER
    already_live = await slot_is_live(db, task.id, cutoff=cutoff)
    if not already_live and await count_live_slots(db, task.tenant_id, cutoff=cutoff) >= limit:
        return None

    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    acquired_at = started_at if started_at is not None else now
    statement = insert(TaskSlot).values(
        task_id=task.id,
        tenant_id=task.tenant_id,
        attempt=task.attempts,
        acquired_at=acquired_at,
        heartbeat_at=now,
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=[TaskSlot.task_id],
            set_={
                "attempt": task.attempts,
                "acquired_at": (
                    acquired_at
                    if new_run or started_at is not None
                    else case(
                        (TaskSlot.attempt != task.attempts, acquired_at),
                        else_=TaskSlot.acquired_at,
                    )
                ),
                "heartbeat_at": now,
            },
        )
    )
    return acquired_at


async def refresh_slot(
    db: AsyncSession,
    task_id: UUID,
    attempt: int,
    *,
    started_at: datetime,
    heartbeat_at: datetime,
) -> bool:
    """Renew a still-live slot owned by this execution generation."""
    result = await db.execute(
        update(TaskSlot)
        .where(
            _slot_identity(task_id, attempt, started_at),
            _live_condition(heartbeat_at - STALE_AFTER),
        )
        .values(heartbeat_at=heartbeat_at)
        .returning(TaskSlot.task_id)
    )
    return result.scalar_one_or_none() is not None


async def release_slot(
    db: AsyncSession, task_id: UUID, attempt: int, *, started_at: datetime | None = None
) -> None:
    await db.execute(delete(TaskSlot).where(_slot_identity(task_id, attempt, started_at)))


async def purge_expired_slots(db: AsyncSession, *, cutoff: datetime | None = None) -> int:
    cutoff = cutoff if cutoff is not None else datetime.now(UTC) - STALE_AFTER
    result = await db.execute(
        delete(TaskSlot)
        .where(~_live_condition(cutoff))
        .execution_options(synchronize_session=False)
    )
    return cast(CursorResult[Any], result).rowcount
