from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentd.agent.llm import LLMResponse
from agentd.models import Base, Event, Task, TaskStatus, Tenant
from agentd.worker.tasks import recover_stale_tasks, run_agent_task


@pytest.fixture
async def worker_db():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def redis():
    async with FakeRedis() as client:
        yield client


async def add_task(worker_db, **fields):
    async with worker_db.begin() as db:
        tenant = Tenant(name="worker-test")
        db.add(tenant)
        await db.flush()
        task = Task(
            tenant_id=tenant.id, input="列出当前目录的文件", trace_id="worker-test", **fields
        )
        db.add(task)
    return task


async def read_task(worker_db, task_id):
    async with worker_db() as db:
        task = await db.get(Task, task_id)
        assert task is not None
        events = list(
            await db.scalars(select(Event).where(Event.task_id == task_id).order_by(Event.seq))
        )
    return task, events


async def test_worker_runs_loop_and_records_events_once(worker_db, redis):
    task = await add_task(worker_db)
    ctx = {"db": worker_db, "redis": redis}
    await run_agent_task(ctx, str(task.id))
    await run_agent_task(ctx, str(task.id))
    result, events = await read_task(worker_db, task.id)
    assert result.status == TaskStatus.SUCCEEDED
    assert result.started_at and result.finished_at and result.output
    assert [event.payload["status"] for event in events if event.type == "status_changed"] == [
        "running",
        "succeeded",
    ]
    assert {"turn_start", "turn_end", "tool_call", "tool_result"} <= {
        event.type for event in events
    }
    assert [event.seq for event in events] == list(range(1, len(events) + 1))


async def test_worker_cancels_in_running_loop(worker_db, redis):
    task = await add_task(worker_db)

    class CancellingLLM:
        async def chat(self, messages: list[Any], tools: list[Any] | None = None) -> LLMResponse:
            await redis.set(f"cancel:{task.id}", "1")
            return LLMResponse(content="must not be committed")

    ctx = {"db": worker_db, "redis": redis, "llm": CancellingLLM()}
    await run_agent_task(ctx, str(task.id))
    result, events = await read_task(worker_db, task.id)
    assert result.status == TaskStatus.CANCELLED
    assert result.finished_at and result.output is None
    assert events[-1].payload["status"] == "cancelled"


async def test_worker_recovers_only_stale_running_tasks(worker_db):
    now = datetime.now(UTC)
    stale = await add_task(
        worker_db, status=TaskStatus.RUNNING, started_at=now - timedelta(minutes=11)
    )
    fresh = await add_task(
        worker_db, status=TaskStatus.RUNNING, started_at=now - timedelta(minutes=9)
    )
    await recover_stale_tasks(worker_db)
    stale, events = await read_task(worker_db, stale.id)
    fresh, _ = await read_task(worker_db, fresh.id)
    assert stale.status == TaskStatus.PENDING
    assert stale.started_at is None and stale.attempts == 1
    assert events[-1].payload["status"] == "pending"
    assert fresh.status == TaskStatus.RUNNING


async def test_periodic_reconcile_recovers_and_enqueues_running_task(worker_db, redis):
    from agentd.worker.settings import WorkerSettings

    task = await add_task(
        worker_db,
        status=TaskStatus.RUNNING,
        started_at=datetime.now(UTC) - timedelta(minutes=11),
    )
    submitted = []

    async def enqueue(function, task_id, *, _job_id):
        submitted.append((function, task_id, _job_id))

    redis.enqueue_job = enqueue
    await WorkerSettings.cron_jobs[0].coroutine({"db": worker_db, "redis": redis})

    recovered, _ = await read_task(worker_db, task.id)
    assert recovered.status == TaskStatus.PENDING
    assert submitted == [("run_agent_task", str(task.id), f"{task.id}:1")]
