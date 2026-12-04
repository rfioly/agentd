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
        worker_db,
        status=TaskStatus.RUNNING,
        started_at=now - timedelta(minutes=9),
        heartbeat_at=now,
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


async def test_heartbeat_recovers_from_database_error(worker_db, redis, monkeypatch):
    import asyncio

    from sqlalchemy.exc import OperationalError

    from agentd.worker import tasks

    task = await add_task(worker_db)
    heartbeat_failures = []
    original_own_run = tasks._own_run

    async def own_run(db, current_task):
        running = asyncio.current_task()
        if running and running.get_name().startswith("heartbeat:") and not heartbeat_failures:
            heartbeat_failures.append(True)
            raise OperationalError("heartbeat", {}, OSError("simulated database disconnect"))
        return await original_own_run(db, current_task)

    class WaitingLLM:
        async def chat(self, messages, tools=None):
            async with asyncio.timeout(2):
                while True:
                    async with worker_db() as db:
                        running = await db.get(Task, task.id)
                        assert running is not None and running.started_at is not None
                        if running.heartbeat_at and running.heartbeat_at > running.started_at:
                            return LLMResponse(content="done")
                    await asyncio.sleep(0.01)

    monkeypatch.setattr(tasks, "HEARTBEAT_INTERVAL", 0.02, raising=False)
    monkeypatch.setattr(tasks, "_own_run", own_run)
    await run_agent_task({"db": worker_db, "redis": redis, "llm": WaitingLLM()}, str(task.id))
    result, _ = await read_task(worker_db, task.id)
    assert result.status == TaskStatus.SUCCEEDED
    assert heartbeat_failures == [True]
    assert not any(job.get_name() == f"heartbeat:{task.id}" for job in asyncio.all_tasks())


async def test_recovery_redelivers_a_crashed_task_with_an_arq_lease(worker_db, redis):
    from arq.constants import in_progress_key_prefix

    from agentd.worker.settings import reconcile_tasks

    class WorkerCrashed(BaseException):
        pass

    class CrashingLLM:
        async def chat(self, messages, tools=None):
            raise WorkerCrashed

    task = await add_task(worker_db)
    arq_id = f"{task.id}:1"
    ctx = {"db": worker_db, "redis": redis}
    with pytest.raises(WorkerCrashed):
        await run_agent_task(ctx | {"llm": CrashingLLM(), "job_id": arq_id}, str(task.id))

    async with worker_db.begin() as db:
        running = await db.get(Task, task.id)
        assert running is not None and running.status == TaskStatus.RUNNING
        running.heartbeat_at = datetime.now(UTC) - timedelta(seconds=40)
    await redis.set(in_progress_key_prefix + arq_id, "1", ex=310)

    submitted = []

    async def enqueue(function, task_id, *, _job_id):
        submitted.append((function, task_id, _job_id))

    redis.enqueue_job = enqueue
    await reconcile_tasks(ctx)
    recovered, events = await read_task(worker_db, task.id)
    assert recovered.status == TaskStatus.PENDING
    assert recovered.heartbeat_at is None
    assert events[-1].payload == {"status": "pending", "attempts": 1, "reason": "worker_recovery"}
    recovered_id = f"{arq_id}:recovery:{events[-1].seq}"
    assert submitted == [("run_agent_task", str(task.id), recovered_id)]
    assert await redis.exists(in_progress_key_prefix + arq_id)

    await run_agent_task(ctx | {"job_id": recovered_id}, str(task.id))
    succeeded, _ = await read_task(worker_db, task.id)
    assert succeeded.status == TaskStatus.SUCCEEDED
    assert succeeded.attempts == 1


@pytest.mark.parametrize(
    "status", [TaskStatus.SUCCEEDED, TaskStatus.CANCELLED, TaskStatus.FAILED, TaskStatus.TIMEOUT]
)
async def test_worker_ignores_duplicate_delivery_of_terminal_task(worker_db, redis, status):
    class UnexpectedLLM:
        async def chat(self, messages, tools=None):
            pytest.fail("terminal tasks must not be executed")

    task = await add_task(worker_db, status=status)
    _, before = await read_task(worker_db, task.id)
    await run_agent_task(
        {"db": worker_db, "redis": redis, "llm": UnexpectedLLM(), "job_id": f"{task.id}:1"},
        str(task.id),
    )
    result, events = await read_task(worker_db, task.id)
    assert result.status == status
    assert len(events) == len(before)


@pytest.mark.parametrize("suffix", ["", ":recovery:2"])
async def test_worker_ignores_deliveries_from_older_attempt(worker_db, redis, suffix):
    task = await add_task(worker_db, attempts=2)
    await run_agent_task(
        {"db": worker_db, "redis": redis, "job_id": f"{task.id}:1{suffix}"}, str(task.id)
    )
    result, events = await read_task(worker_db, task.id)
    assert result.status == TaskStatus.PENDING
    assert not events


async def test_worker_persists_tool_records_with_measured_duration(worker_db, redis):
    from agentd.agent.llm import ToolCall as LLMToolCall
    from agentd.models import ToolCall

    class CallsLLM:
        async def chat(self, messages, tools=None):
            if messages[-1].role == "tool":
                return LLMResponse(content="done")
            return LLMResponse(
                tool_calls=[
                    LLMToolCall("success", "shell", {"cmd": "printf stage3"}),
                    LLMToolCall("unknown", "unregistered", {}),
                    LLMToolCall("invalid", "shell", {}),
                ]
            )

    task = await add_task(worker_db)
    ctx = {"db": worker_db, "redis": redis, "llm": CallsLLM()}
    await run_agent_task(ctx, str(task.id))
    async with worker_db() as db:
        calls = (
            await db.scalars(
                select(ToolCall).where(ToolCall.task_id == task.id).order_by(ToolCall.seq)
            )
        ).all()
    assert [call.seq for call in calls] == [1, 2, 3]
    assert [call.status for call in calls] == ["ok", "unknown_tool", "bad_args"]
    assert calls[0].args == {"cmd": "printf stage3"}
    assert calls[0].result["stdout"] == "stage3"
    assert calls[1].error and calls[2].error
    assert all(call.duration_ms and call.duration_ms > 0 for call in calls)

    _, events = await read_task(worker_db, task.id)
    call_events = {event.payload["id"]: event.seq for event in events if event.type == "tool_call"}
    for event in events:
        if event.type in {"tool_result", "tool_error"}:
            assert event.payload["call_seq"] == call_events[event.payload["id"]]


async def test_saturated_tenant_claim_defers_but_other_tenant_can_run(worker_db, redis):
    from agentd.worker.tasks import ClaimOutcome, _claim

    first = await add_task(worker_db)
    other = await add_task(worker_db)
    async with worker_db.begin() as db:
        tenant = await db.get(Tenant, first.tenant_id)
        assert tenant is not None
        tenant.quota_concurrent = 1
        second = Task(tenant_id=tenant.id, input=first.input, trace_id="quota-second")
        db.add(second)

    assert (await _claim(worker_db, redis, first.id, None))[0] == ClaimOutcome.RUN
    assert (await _claim(worker_db, redis, second.id, None))[0] == ClaimOutcome.DEFER
    assert (await _claim(worker_db, redis, other.id, None))[0] == ClaimOutcome.RUN
    still_pending, events = await read_task(worker_db, second.id)
    assert still_pending.status == TaskStatus.PENDING and not events


async def test_deferral_preserves_pending_and_delivery_is_claimable(worker_db, redis):
    from agentd.worker.tasks import _claim, _finish

    first = await add_task(worker_db)
    async with worker_db.begin() as db:
        tenant = await db.get(Tenant, first.tenant_id)
        assert tenant is not None
        tenant.quota_concurrent = 1
        blocked = Task(tenant_id=tenant.id, input=first.input, trace_id="will-defer")
        db.add(blocked)

    _, active = await _claim(worker_db, redis, first.id, None)
    assert active is not None
    submitted = []

    async def enqueue(function, task_id, *, _job_id, _defer_by):
        submitted.append((function, task_id, _job_id, _defer_by))

    redis.enqueue_job = enqueue
    await run_agent_task({"db": worker_db, "redis": redis}, str(blocked.id))
    [(function, identifier, delivery, delay)] = submitted
    assert function == "run_agent_task" and identifier == str(blocked.id)
    assert delivery.startswith(f"{blocked.id}:1:defer:")
    assert timedelta(seconds=5) <= delay <= timedelta(seconds=7)
    assert (await read_task(worker_db, blocked.id))[0].status == TaskStatus.PENDING

    await _finish(worker_db, redis, active, TaskStatus.SUCCEEDED)
    await run_agent_task({"db": worker_db, "redis": redis, "job_id": delivery}, str(blocked.id))
    assert (await read_task(worker_db, blocked.id))[0].status == TaskStatus.SUCCEEDED


async def test_worker_heartbeat_renews_the_slot(worker_db, redis, monkeypatch):
    import asyncio

    from agentd.models import TaskSlot
    from agentd.worker.tasks import _claim, _heartbeat

    task = await add_task(worker_db)
    _, claimed = await _claim(worker_db, redis, task.id, None)
    assert claimed is not None

    async def read_beat():
        async with worker_db() as db:
            slot = await db.get(TaskSlot, task.id)
            assert slot is not None
            return slot.heartbeat_at

    acquired = await read_beat()
    assert acquired is not None
    monkeypatch.setattr("agentd.worker.tasks.HEARTBEAT_INTERVAL", 0.02)
    heartbeat = asyncio.create_task(_heartbeat(worker_db, claimed))
    try:
        # 这里不能高频轮询：worker_db 是内存 SQLite + StaticPool，全测试共用一条
        # DBAPI 连接。读会话 close() 时的 rollback 会把心跳事务里刚写入的
        # heartbeat_at 一起回滚掉，于是循环永远看不到变化。改成「先让出一段时间
        # 不持有会话，再短读一次」，两次读之间给心跳留出完整提交窗口。
        async with asyncio.timeout(5):
            for _ in range(10):
                await asyncio.sleep(0.1)
                if (await read_beat()) != acquired:
                    break
            else:
                pytest.fail("slot heartbeat did not advance")
    finally:
        heartbeat.cancel()
        with pytest.raises(asyncio.CancelledError):
            await heartbeat


async def test_old_worker_finish_cannot_release_recovered_run_slot(worker_db, redis):
    from agentd.models import TaskSlot
    from agentd.worker.tasks import _claim, _finish

    task = await add_task(worker_db)
    _, old = await _claim(worker_db, redis, task.id, None)
    assert old is not None
    async with worker_db.begin() as db:
        row = await db.get(Task, task.id)
        slot = await db.get(TaskSlot, task.id)
        assert row is not None and slot is not None
        row.heartbeat_at = slot.heartbeat_at = datetime.now(UTC) - timedelta(seconds=40)

    await recover_stale_tasks(worker_db)
    _, recovered = await _claim(worker_db, redis, task.id, None)
    assert recovered is not None and recovered.started_at != old.started_at
    assert recovered.attempts == old.attempts
    await _finish(worker_db, redis, old, TaskStatus.SUCCEEDED)

    async with worker_db() as db:
        assert await db.get(TaskSlot, task.id) is not None
        current = await db.get(Task, task.id)
        assert current is not None and current.status == TaskStatus.RUNNING
    await _finish(worker_db, redis, recovered, TaskStatus.SUCCEEDED)
    async with worker_db() as db:
        assert await db.get(TaskSlot, task.id) is None
