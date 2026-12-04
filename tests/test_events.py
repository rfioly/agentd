"""Event sequencing, replay, and worker heartbeat contracts."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from agentd.agent.llm import LLMResponse, Message
from agentd.config import Settings
from agentd.deps import get_db, hash_api_key
from agentd.main import create_app
from agentd.models import ApiKey, Base, Event, Task, TaskStatus, Tenant
from agentd.task_state import append_event
from agentd.worker.tasks import run_agent_task

KEY = "test-event-tenant-key"
OTHER_KEY = "test-event-other-key"


@pytest.fixture
async def event_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def postgres_event_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Use a private PostgreSQL schema because SQLite cannot test row locks."""
    url = Settings().database_url
    name = f"test_events_{uuid4().hex}"
    admin = create_async_engine(url)
    try:
        async with admin.begin() as connection:
            await connection.execute(CreateSchema(name))

        try:
            engine = create_async_engine(
                url, connect_args={"server_settings": {"search_path": name}}
            )
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                yield async_sessionmaker(engine, expire_on_commit=False)
            finally:
                await engine.dispose()
        finally:
            async with admin.begin() as connection:
                await connection.execute(DropSchema(name, cascade=True))
    finally:
        await admin.dispose()


async def add_task(sessions: async_sessionmaker[AsyncSession]) -> UUID:
    async with sessions.begin() as db:
        tenant = Tenant(name="Event test tenant")
        db.add(tenant)
        await db.flush()
        task = Task(tenant_id=tenant.id, input="列出当前目录的文件", trace_id=uuid4().hex)
        db.add(task)
        await db.flush()
        return task.id


async def stored_sequences(sessions: async_sessionmaker[AsyncSession], task_id: UUID) -> list[int]:
    async with sessions() as db:
        return list(
            await db.scalars(select(Event.seq).where(Event.task_id == task_id).order_by(Event.seq))
        )


async def test_concurrent_event_writes_serialize_with_task_row_lock(
    postgres_event_db: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await add_task(postgres_event_db)
    start = asyncio.Barrier(10)

    async def write(index: int) -> None:
        await start.wait()
        async with postgres_event_db.begin() as db:
            task = await db.scalar(select(Task).where(Task.id == task_id).with_for_update())
            assert task is not None
            await append_event(db, task, "test_event", {"index": index})

    async with asyncio.timeout(10):
        async with asyncio.TaskGroup() as group:
            for index in range(10):
                group.create_task(write(index))

    assert await stored_sequences(postgres_event_db, task_id) == list(range(1, 11))


async def test_concurrent_event_writes_without_task_lock_violate_unique_index(
    postgres_event_db: async_sessionmaker[AsyncSession],
) -> None:
    task_id = await add_task(postgres_event_db)
    before_commit = asyncio.Barrier(2)

    async def write(index: int) -> None:
        async with postgres_event_db.begin() as db:
            task = await db.get(Task, task_id)
            assert task is not None
            await append_event(db, task, "test_event", {"index": index})
            # Both transactions must read max(seq) before either one inserts a row.
            await before_commit.wait()

    async with asyncio.timeout(10):
        results = await asyncio.gather(write(0), write(1), return_exceptions=True)

    assert results.count(None) == 1
    errors = [error for error in results if error is not None]
    [duplicate] = errors
    assert isinstance(duplicate, IntegrityError)
    assert "ix_events_task_seq" in str(duplicate)
    assert await stored_sequences(postgres_event_db, task_id) == [1]


@dataclass
class EventApi:
    client: AsyncClient
    path: str


def bearer(key: str = KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
async def event_api(
    event_db: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[EventApi]:
    task_id = await add_task(event_db)
    async with event_db.begin() as db:
        task = await db.get(Task, task_id)
        assert task is not None
        other_tenant = Tenant(name="Another event test tenant")
        db.add(other_tenant)
        await db.flush()
        db.add_all(
            [
                ApiKey(
                    tenant_id=tenant_id,
                    key_hash=hash_api_key(settings.api_key_salt, key),
                    prefix=key[:12],
                )
                for tenant_id, key in ((task.tenant_id, KEY), (other_tenant.id, OTHER_KEY))
            ]
        )
        db.add_all(
            Event(task_id=task_id, seq=seq, type="status_changed", payload={"index": seq})
            for seq in (3, 1, 2)
        )

    async def get_test_db() -> AsyncIterator[AsyncSession]:
        async with event_db() as db:
            yield db

    app = create_app(settings)
    app.dependency_overrides[get_db] = get_test_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield EventApi(client, f"/v1/tasks/{task_id}/events")


async def test_event_replay_is_in_ascending_sequence(event_api: EventApi) -> None:
    response = await event_api.client.get(event_api.path, headers=bearer())
    assert response.status_code == 200, response.text
    page = response.json()
    assert [item["seq"] for item in page["items"]] == [1, 2, 3]
    assert page["items"][0].keys() == {"id", "task_id", "seq", "type", "payload", "created_at"}
    assert page["items"][0]["payload"] == {"index": 1}
    assert page["next_after_seq"] == 3
    assert page["has_more"] is False


async def test_event_replay_reads_after_sequence(event_api: EventApi) -> None:
    response = await event_api.client.get(event_api.path, headers=bearer(), params={"after_seq": 1})
    assert response.status_code == 200, response.text
    page = response.json()
    assert [item["seq"] for item in page["items"]] == [2, 3]
    assert page["next_after_seq"] == 3

    for after_seq in (3, 2**31):
        response = await event_api.client.get(
            event_api.path, headers=bearer(), params={"after_seq": after_seq}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"items": [], "next_after_seq": after_seq, "has_more": False}


@pytest.mark.parametrize(("limit", "has_more"), [(3, False), (2, True)])
async def test_event_replay_has_more_requires_an_extra_row(
    event_api: EventApi, limit: int, has_more: bool
) -> None:
    response = await event_api.client.get(event_api.path, headers=bearer(), params={"limit": limit})
    assert response.status_code == 200, response.text
    page = response.json()
    assert len(page["items"]) == limit
    assert page["next_after_seq"] == limit
    assert page["has_more"] is has_more


async def test_event_replay_is_tenant_scoped(event_api: EventApi) -> None:
    response = await event_api.client.get(event_api.path, headers=bearer(OTHER_KEY))
    assert response.status_code == 404


async def test_event_replay_rejects_negative_after_seq(event_api: EventApi) -> None:
    response = await event_api.client.get(
        event_api.path, headers=bearer(), params={"after_seq": -1}
    )
    assert response.status_code == 422


async def test_worker_records_heartbeat_while_task_is_running(
    postgres_event_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("agentd.worker.tasks.HEARTBEAT_INTERVAL", 0.05)
    task_id = await add_task(postgres_event_db)
    entered = asyncio.Event()
    release = asyncio.Event()

    class WaitingLLM:
        async def chat(
            self, messages: list[Message], tools: list[dict[str, Any]] | None = None
        ) -> LLMResponse:
            entered.set()
            await release.wait()
            return LLMResponse(content="Finished")

    async with FakeRedis() as queue:
        ctx = {"db": postgres_event_db, "redis": queue, "llm": WaitingLLM()}
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(run_agent_task(ctx, str(task_id)))
            try:
                await entered.wait()
                async with postgres_event_db() as db:
                    initial = await db.get(Task, task_id)
                    assert initial is not None
                    assert initial.status == TaskStatus.RUNNING
                    first_heartbeat = initial.heartbeat_at
                    assert first_heartbeat is not None

                while True:
                    await asyncio.sleep(0.01)
                    async with postgres_event_db() as db:
                        current = await db.get(Task, task_id)
                        assert current is not None
                        assert current.status == TaskStatus.RUNNING
                        assert current.heartbeat_at is not None
                        if current.heartbeat_at > first_heartbeat:
                            break
            finally:
                release.set()


async def test_worker_publishes_only_committed_events_even_when_redis_fails(
    postgres_event_db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from redis.exceptions import ConnectionError as RedisConnectionError

    task_id = await add_task(postgres_event_db)
    attempted: list[int] = []

    async def publish(channel: str, message: str) -> int:
        assert channel == f"task:{task_id}"
        data = json.loads(message)
        async with postgres_event_db() as db:
            stored = await db.scalar(
                select(Event).where(Event.task_id == task_id, Event.seq == data["seq"])
            )
            assert stored is not None
            assert data == {"seq": stored.seq, "type": stored.type, "payload": stored.payload}
            attempted.append(stored.seq)
        if len(attempted) == 1:
            raise RedisConnectionError("simulated publish failure")
        return 1

    async with FakeRedis() as queue:
        monkeypatch.setattr(queue, "publish", publish)
        await run_agent_task({"db": postgres_event_db, "redis": queue}, str(task_id))

    assert attempted
    assert attempted == await stored_sequences(postgres_event_db, task_id)
    async with postgres_event_db() as db:
        task = await db.get(Task, task_id)
        assert task is not None and task.status == TaskStatus.SUCCEEDED
