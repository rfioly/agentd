"""Test PostgreSQL concurrency-slot accounting with real transactions."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from agentd.config import Settings
from agentd.core.constants import STALE_AFTER
from agentd.models import Base, Task, TaskSlot, Tenant
from agentd.slot import (
    count_live_slots,
    purge_expired_slots,
    refresh_slot,
    release_slot,
    slot_is_live,
    try_acquire_slot,
)


@pytest.fixture
async def postgres_slot_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    url = Settings().database_url
    name = f"test_slots_{uuid4().hex}"
    admin = create_async_engine(url)
    try:
        async with admin.begin() as conn:
            await conn.execute(CreateSchema(name))
        try:
            engine = create_async_engine(
                url, connect_args={"server_settings": {"search_path": name}}
            )
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                yield async_sessionmaker(engine, expire_on_commit=False)
            finally:
                await engine.dispose()
        finally:
            async with admin.begin() as conn:
                await conn.execute(DropSchema(name, cascade=True))
    finally:
        await admin.dispose()


async def create_tasks(
    db: AsyncSession, *, tenant: Tenant | None = None, count: int = 1
) -> list[Task]:
    if tenant is None:
        tenant = Tenant(name="slot-test", quota_concurrent=1)
        db.add(tenant)
        await db.flush()
    tasks = [
        Task(tenant_id=tenant.id, input="list files", trace_id=uuid4().hex) for _ in range(count)
    ]
    db.add_all(tasks)
    await db.flush()
    return tasks


async def test_redelivery_does_not_double_count(
    postgres_slot_db: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_slot_db.begin() as db:
        [task] = await create_tasks(db)
        for _ in range(3):
            assert await try_acquire_slot(db, task, 1)
            assert await count_live_slots(db, task.tenant_id) == 1

    async with postgres_slot_db() as db:
        slots = (await db.scalars(select(TaskSlot))).all()
        assert len(slots) == 1
        assert slots[0].task_id == task.id
        assert slots[0].attempt == task.attempts


async def test_release_binds_to_attempt(
    postgres_slot_db: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_slot_db.begin() as db:
        [task] = await create_tasks(db)
        assert await try_acquire_slot(db, task, 1)
        await release_slot(db, task.id, 2)
        assert await slot_is_live(db, task.id)
        await release_slot(db, task.id, 1)
        assert not await slot_is_live(db, task.id)


async def test_stale_slot_reclaimed(
    postgres_slot_db: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_slot_db.begin() as db:
        first, next_task = await create_tasks(db, count=2)
        token = datetime.now(UTC)
        assert await try_acquire_slot(db, first, 1, started_at=token)
        await db.execute(
            update(TaskSlot)
            .where(TaskSlot.task_id == first.id)
            .values(heartbeat_at=datetime.now(UTC) - STALE_AFTER - timedelta(seconds=1))
        )
        assert not await refresh_slot(
            db, first.id, first.attempts, started_at=token, heartbeat_at=datetime.now(UTC)
        )
        assert await count_live_slots(db, first.tenant_id) == 0
        assert await try_acquire_slot(db, next_task, 1)
        assert await purge_expired_slots(db) == 1
        assert (await db.scalars(select(TaskSlot.task_id))).all() == [next_task.id]


async def test_old_run_cannot_refresh_or_release_recovered_same_attempt_slot(
    postgres_slot_db: async_sessionmaker[AsyncSession],
) -> None:
    old_token = datetime.now(UTC) - timedelta(seconds=3)
    new_token = old_token + timedelta(seconds=1)
    async with postgres_slot_db.begin() as db:
        [task] = await create_tasks(db)
        assert await try_acquire_slot(db, task, started_at=old_token)
        assert await try_acquire_slot(db, task, started_at=new_token)
        original_heartbeat = await db.scalar(
            select(TaskSlot.heartbeat_at).where(TaskSlot.task_id == task.id)
        )
        new_heartbeat = datetime.now(UTC) + timedelta(seconds=1)
        await refresh_slot(
            db, task.id, task.attempts, started_at=old_token, heartbeat_at=new_heartbeat
        )
        await release_slot(db, task.id, task.attempts, started_at=old_token)
        assert (
            await db.scalar(select(TaskSlot.heartbeat_at).where(TaskSlot.task_id == task.id))
            == original_heartbeat
        )

        await refresh_slot(
            db, task.id, task.attempts, started_at=new_token, heartbeat_at=new_heartbeat
        )
        slot = await db.get(TaskSlot, task.id)
        assert slot is not None
        assert slot.acquired_at == new_token
        assert slot.heartbeat_at == new_heartbeat
        await release_slot(db, task.id, task.attempts, started_at=new_token)
        assert not await slot_is_live(db, task.id)


async def test_concurrent_acquisitions_serialize_on_tenant(
    postgres_slot_db: async_sessionmaker[AsyncSession],
) -> None:
    async with postgres_slot_db.begin() as db:
        first, second = await create_tasks(db, count=2)
    acquired = asyncio.Event()
    allow_commit = asyncio.Event()
    backend_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    async def acquire_first() -> bool:
        async with postgres_slot_db.begin() as db:
            task = await db.get(Task, first.id)
            assert task is not None
            outcome = await try_acquire_slot(db, task)
            acquired.set()
            await allow_commit.wait()
            return outcome

    async def acquire_second(task_id: UUID) -> bool:
        async with postgres_slot_db.begin() as db:
            task = await db.get(Task, task_id)
            assert task is not None
            pid = await db.scalar(select(func.pg_backend_pid()))
            assert isinstance(pid, int)
            backend_pid.set_result(pid)
            return await try_acquire_slot(db, task)

    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as group:
            first_result = group.create_task(acquire_first())
            await acquired.wait()
            second_result = group.create_task(acquire_second(second.id))
            try:
                pid = await backend_pid
                async with postgres_slot_db() as observer:
                    while not second_result.done():
                        blockers = await observer.scalar(select(func.pg_blocking_pids(pid)))
                        if blockers:
                            break
                        await asyncio.sleep(0.01)
                assert not second_result.done(), "second acquire bypassed the tenant row lock"
            finally:
                allow_commit.set()

    assert first_result.result()
    assert not second_result.result()
    async with postgres_slot_db() as db:
        assert await count_live_slots(db, first.tenant_id) == 1
