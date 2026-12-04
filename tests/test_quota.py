"""Tenant quota tests with isolated PostgreSQL state and Fakeredis."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from uuid import UUID, uuid4

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema
from structlog.testing import capture_logs

from agentd.config import Settings
from agentd.deps import get_db, get_task_queue, hash_api_key
from agentd.main import create_app
from agentd.models import ApiKey, Base, Task, Tenant

KEY = "quota-test-key"


@pytest.fixture
async def quota_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Use a private PostgreSQL schema so the API tests exercise row locks."""
    url = Settings().database_url
    schema = f"test_quota_{uuid4().hex}"
    admin = create_async_engine(url)
    try:
        async with admin.begin() as connection:
            await connection.execute(CreateSchema(schema))

        try:
            engine = create_async_engine(
                url, connect_args={"server_settings": {"search_path": schema}}
            )
            try:
                async with engine.begin() as connection:
                    await connection.run_sync(Base.metadata.create_all)
                yield async_sessionmaker(engine, expire_on_commit=False)
            finally:
                await engine.dispose()
        finally:
            async with admin.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
    finally:
        await admin.dispose()


class QuotaQueue(FakeRedis):
    async def enqueue_job(self, function: str, task_id: str, *, _job_id: str) -> None:
        # Simulate the submission connection failing too when Redis is unavailable.
        await self.ping()


@dataclass
class QuotaApi:
    client: AsyncClient
    tenant_id: UUID
    redis: FakeServer

    async def submit(self) -> Response:
        return await self.client.post(
            "/v1/tasks",
            headers={"Authorization": f"Bearer {KEY}"},
            json={"input": "List files"},
        )


@pytest.fixture
async def quota_api(
    quota_db: async_sessionmaker[AsyncSession], settings: Settings
) -> AsyncIterator[QuotaApi]:
    async with quota_db.begin() as db:
        tenant = Tenant(
            name="Quota test tenant", quota_concurrent=5, quota_daily=100, rate_limit_rps=10
        )
        db.add(tenant)
        await db.flush()
        db.add(
            ApiKey(
                tenant_id=tenant.id, key_hash=hash_api_key(settings.api_key_salt, KEY), prefix=KEY
            )
        )

    async def get_test_db() -> AsyncIterator[AsyncSession]:
        async with quota_db() as db:
            yield db

    redis = FakeServer()
    async with QuotaQueue(server=redis) as queue:

        async def get_test_queue() -> QuotaQueue:
            return queue

        app = create_app(settings)
        app.dependency_overrides[get_db] = get_test_db
        app.dependency_overrides[get_task_queue] = get_test_queue
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield QuotaApi(client, tenant.id, redis)


async def test_rate_limit_rejects(
    quota_api: QuotaApi,
    quota_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agentd.api.limits.time", lambda: 1000)
    async with quota_db.begin() as db:
        await db.execute(
            update(Tenant).where(Tenant.id == quota_api.tenant_id).values(rate_limit_rps=3)
        )

    assert [(await quota_api.submit()).status_code for _ in range(3)] == [202, 202, 202]
    response = await quota_api.submit()
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "1"
    assert response.json()["detail"] == "Rate limit exceeded"


async def test_rate_limit_fail_open(
    quota_api: QuotaApi, quota_db: async_sessionmaker[AsyncSession]
) -> None:
    quota_api.redis.connected = False
    with capture_logs() as logs:
        response = await quota_api.submit()

    assert response.status_code == 202, response.text
    assert any(
        event["event"] == "rate_limit_unavailable" and event["log_level"] == "warning"
        for event in logs
    )
    async with quota_db() as db:
        count = await db.scalar(select(func.count()).select_from(Task))
    assert count == 1


async def test_daily_quota_rejects(
    quota_api: QuotaApi,
    quota_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = datetime(2026, 1, 1, 23, 59, 58, 500_000, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return clock.astimezone(tz)

    monkeypatch.setattr("agentd.api.limits.datetime", FixedDatetime)
    async with quota_db.begin() as db:
        await db.execute(
            update(Tenant).where(Tenant.id == quota_api.tenant_id).values(quota_daily=2)
        )
        db.add(
            Task(
                tenant_id=quota_api.tenant_id,
                input="Yesterday's task",
                trace_id=uuid4().hex,
                created_at=clock - timedelta(days=1),
            )
        )

    assert [(await quota_api.submit()).status_code for _ in range(2)] == [202, 202]
    response = await quota_api.submit()
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "2"
    assert response.json()["detail"] == "Daily task quota exhausted (2)"

    clock += timedelta(seconds=2)
    assert (await quota_api.submit()).status_code == 202


async def test_concurrent_submissions_obey_daily_quota(
    quota_api: QuotaApi, quota_db: async_sessionmaker[AsyncSession]
) -> None:
    async with quota_db.begin() as db:
        await db.execute(
            update(Tenant).where(Tenant.id == quota_api.tenant_id).values(quota_daily=2)
        )

    start = asyncio.Barrier(6)

    async def submit() -> int:
        await start.wait()
        return (await quota_api.submit()).status_code

    async with asyncio.timeout(10):
        statuses = await asyncio.gather(*(submit() for _ in range(6)))
    assert sorted(statuses) == [202, 202, 429, 429, 429, 429]

    async with quota_db() as db:
        count = await db.scalar(
            select(func.count()).select_from(Task).where(Task.tenant_id == quota_api.tenant_id)
        )
    assert count == 2
