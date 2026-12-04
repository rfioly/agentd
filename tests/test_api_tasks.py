"""Stage 2 task API tests with an isolated database and task queue."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import pytest
from arq.jobs import Job
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.config import Settings
from agentd.deps import get_db, get_task_queue, hash_api_key
from agentd.main import create_app
from agentd.models import ApiKey, Base, Event, Task, TaskStatus, Tenant, ToolCall

KEY = "dev-key-tenant-one"
OTHER_KEY = "dev-key-tenant-two"
REVOKED_KEY = "dev-key-revoked"


class TestQueue(FakeRedis):
    __test__ = False

    def __init__(self) -> None:
        super().__init__()
        self.jobs: list[tuple[str, str, str]] = []

    async def enqueue_job(self, function: str, task_id: str, *, _job_id: str) -> Job:
        self.jobs.append((function, task_id, _job_id))
        return Job(_job_id, redis=self)


@dataclass
class TaskApi:
    client: AsyncClient
    sessions: async_sessionmaker[AsyncSession]
    queue: TestQueue


@pytest.fixture
async def task_api(settings: Settings) -> AsyncIterator[TaskApi]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with sessions.begin() as session:
            tenant = Tenant(name="Tenant One")
            other_tenant = Tenant(name="Tenant Two")
            session.add_all([tenant, other_tenant])
            await session.flush()
            session.add_all(
                [
                    ApiKey(
                        tenant_id=tenant.id,
                        key_hash=hash_api_key(settings.api_key_salt, KEY),
                        prefix=KEY[:12],
                    ),
                    ApiKey(
                        tenant_id=other_tenant.id,
                        key_hash=hash_api_key(settings.api_key_salt, OTHER_KEY),
                        prefix=OTHER_KEY[:12],
                    ),
                    ApiKey(
                        tenant_id=tenant.id,
                        key_hash=hash_api_key(settings.api_key_salt, REVOKED_KEY),
                        prefix=REVOKED_KEY[:12],
                        revoked_at=datetime.now(UTC),
                    ),
                ]
            )

        async with TestQueue() as queue:

            async def get_test_db() -> AsyncIterator[AsyncSession]:
                async with sessions() as session:
                    yield session

            def get_test_queue() -> TestQueue:
                return queue

            app = create_app(settings)
            app.dependency_overrides[get_db] = get_test_db
            app.dependency_overrides[get_task_queue] = get_test_queue

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                yield TaskApi(ac, sessions, queue)
    finally:
        await engine.dispose()


def authorization(key: str = KEY) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def create_task(
    client: AsyncClient, task_input: str = "List files", key: str = KEY
) -> dict[str, str]:
    response = await client.post(
        "/v1/tasks", headers=authorization(key), json={"input": task_input}
    )
    assert response.status_code == 202, response.text
    return response.json()


async def test_list_requires_bearer_key(client: AsyncClient) -> None:
    response = await client.get("/v1/tasks")
    assert response.status_code == 401


@pytest.mark.parametrize("key", ["unknown-key", REVOKED_KEY])
async def test_invalid_or_revoked_bearer_key_is_rejected(task_api: TaskApi, key: str) -> None:
    response = await task_api.client.get("/v1/tasks", headers=authorization(key))
    assert response.status_code == 401


async def test_create_persists_pending_task_and_enqueues_it(task_api: TaskApi) -> None:
    task = await create_task(task_api.client)
    assert task.keys() == {"id", "status", "trace_id"}
    assert task["status"] == "pending"
    assert len(task["trace_id"]) == 32
    int(task["trace_id"], 16)

    async with task_api.sessions() as session:
        row = await session.get(Task, UUID(task["id"]))
        assert row is not None
        assert row.input == "List files"
        assert row.status == TaskStatus.PENDING
        assert row.trace_id == task["trace_id"]
        assert row.attempts == 1

    [(function, task_id, _)] = task_api.queue.jobs
    assert (function, task_id) == ("run_agent_task", task["id"])


async def test_list_filters_status_and_tenant(task_api: TaskApi) -> None:
    client = task_api.client
    pending = await create_task(client, "Pending")
    cancelled = await create_task(client, "Cancelled")
    await create_task(client, "Other tenant", key=OTHER_KEY)
    response = await client.post(f"/v1/tasks/{cancelled['id']}/cancel", headers=authorization())
    assert response.status_code == 200, response.text

    response = await client.get("/v1/tasks", headers=authorization(), params={"status": "pending"})
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [pending["id"]]
    assert response.json()["next_cursor"] is None

    response = await client.get(
        "/v1/tasks", headers=authorization(), params={"status": "cancelled"}
    )
    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [cancelled["id"]]


async def test_cursor_orders_equal_timestamps_by_id(task_api: TaskApi) -> None:
    client = task_api.client
    ids = [(await create_task(client))["id"] for _ in range(3)]
    async with task_api.sessions.begin() as session:
        await session.execute(
            update(Task)
            .where(Task.id.in_([UUID(id_) for id_ in ids]))
            .values(created_at=datetime(2026, 1, 1, tzinfo=UTC))
        )

    seen_ids = []
    params: dict[str, int | str] = {"limit": 1}
    for page in range(3):
        response = await client.get("/v1/tasks", headers=authorization(), params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        [item] = body["items"]
        seen_ids.append(item["id"])
        cursor = body["next_cursor"]
        if page < 2:
            assert isinstance(cursor, str) and cursor
            params["cursor"] = cursor
        else:
            assert cursor is None

    assert seen_ids == sorted(ids, reverse=True)


async def test_detail_includes_tool_calls_in_sequence(task_api: TaskApi) -> None:
    task = await create_task(task_api.client)
    async with task_api.sessions.begin() as session:
        session.add_all(
            ToolCall(
                task_id=UUID(task["id"]),
                seq=seq,
                tool_name="fs_read",
                args={"path": "example.txt"},
                result={"ok": True},
                status="succeeded",
                duration_ms=5,
            )
            for seq in (2, 1)
        )

    response = await task_api.client.get(f"/v1/tasks/{task['id']}", headers=authorization())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == task["id"]
    assert [call["seq"] for call in body["tool_calls"]] == [1, 2]
    assert body["tool_calls"][0]["tool_name"] == "fs_read"
    assert body["tool_calls"][0]["args"] == {"path": "example.txt"}


async def test_other_tenant_cannot_read_cancel_or_retry_task(task_api: TaskApi) -> None:
    task = await create_task(task_api.client)
    url = f"/v1/tasks/{task['id']}"
    headers = authorization(OTHER_KEY)

    assert (await task_api.client.get(url, headers=headers)).status_code == 404
    assert (await task_api.client.post(f"{url}/cancel", headers=headers)).status_code == 404
    assert (await task_api.client.post(f"{url}/retry", headers=headers)).status_code == 404


async def test_cancel_pending_task(task_api: TaskApi) -> None:
    client = task_api.client
    task = await create_task(client)
    headers = authorization()
    url = f"/v1/tasks/{task['id']}"

    response = await client.post(f"{url}/cancel", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    detail = (await client.get(url, headers=headers)).json()
    assert detail["status"] == "cancelled"
    assert detail["finished_at"] is not None

    async with task_api.sessions() as session:
        events = list(
            await session.scalars(
                select(Event).where(Event.task_id == UUID(task["id"])).order_by(Event.seq)
            )
        )
    assert [event.payload["status"] for event in events if event.type == "status_changed"] == [
        "pending",
        "cancelled",
    ]


async def test_cancel_running_task_sets_worker_flag(task_api: TaskApi) -> None:
    client = task_api.client
    task = await create_task(client)
    async with task_api.sessions.begin() as session:
        row = await session.get(Task, UUID(task["id"]))
        assert row is not None
        row.status = TaskStatus.RUNNING
        row.started_at = datetime.now(UTC)

    response = await client.post(f"/v1/tasks/{task['id']}/cancel", headers=authorization())
    assert response.status_code == 200, response.text
    assert await task_api.queue.exists(f"cancel:{task['id']}") == 1


async def test_retry_increments_attempts_and_preserves_trace(task_api: TaskApi) -> None:
    client = task_api.client
    task = await create_task(client)
    async with task_api.sessions.begin() as session:
        row = await session.get(Task, UUID(task["id"]))
        assert row is not None
        row.status = TaskStatus.FAILED
        row.error = "test failure"
        row.started_at = row.finished_at = datetime.now(UTC)

    headers = authorization()
    url = f"/v1/tasks/{task['id']}"
    response = await client.post(f"{url}/retry", headers=headers)
    assert response.status_code in (200, 202), response.text

    response = await client.get(url, headers=headers)
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["id"] == task["id"]
    assert detail["attempts"] == 2
    assert detail["status"] == "pending"
    assert detail["trace_id"] == task["trace_id"]
    assert detail["error"] is None
    assert detail["started_at"] is None
    assert detail["finished_at"] is None
    [initial, retry] = task_api.queue.jobs
    assert initial[:2] == retry[:2] == ("run_agent_task", task["id"])
    assert initial[2] != retry[2]

    response = await client.post(f"{url}/retry", headers=headers)
    assert response.status_code == 409
