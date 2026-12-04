"""Metrics and trace contracts at the API boundary."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID

import pytest
from arq.constants import default_queue_name
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from prometheus_client import CollectorRegistry, generate_latest
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.config import Settings
from agentd.core.metrics import API_REGISTRY, TASK_DURATION_BUCKETS
from agentd.deps import get_db, get_tenant
from agentd.main import create_app
from agentd.models import Base, Task, Tenant


def sample_value(
    registry: CollectorRegistry, name: str, labels: dict[str, str] | None = None
) -> float:
    for metric in text_string_to_metric_families(generate_latest(registry).decode()):
        for sample in metric.samples:
            if sample.name == name and sample.labels == (labels or {}):
                return float(sample.value)
    return 0.0


class MetricsQueue(FakeRedis):
    async def enqueue_job(self, function: str, task_id: str, *, _job_id: str) -> None:
        pass


@dataclass
class MetricsApi:
    client: AsyncClient
    app: FastAPI
    redis: FakeServer
    db: async_sessionmaker[AsyncSession]


@pytest.fixture
async def metrics_api(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[MetricsApi]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with maker.begin() as db:
            tenant = Tenant(name="Metrics test tenant")
            db.add(tenant)

        async def override_db() -> AsyncIterator[AsyncSession]:
            async with maker() as db:
                yield db

        async def override_tenant() -> Tenant:
            return tenant

        monkeypatch.setattr("agentd.api.metrics_route.get_sessionmaker", lambda: maker)
        monkeypatch.setattr("agentd.api.metrics_route.timestamp_ms", lambda: 1_000_000)

        redis = FakeServer()
        async with MetricsQueue(server=redis) as queue:
            await queue.zadd(
                default_queue_name,
                {"ready-old": 999_999, "ready-now": 1_000_000, "delayed": 1_000_001},
            )
            app = create_app(settings)
            app.state.task_queue = queue
            app.dependency_overrides[get_db] = override_db
            app.dependency_overrides[get_tenant] = override_tenant
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                yield MetricsApi(ac, app, redis, maker)
    finally:
        await engine.dispose()


async def test_metrics_endpoint_returns_prometheus_text(metrics_api: MetricsApi) -> None:
    response = await metrics_api.client.get("/metrics")

    assert response.status_code == 200
    assert "text/plain" in response.headers["Content-Type"]
    assert "# TYPE agent_queue_depth gauge" in response.text
    assert 'agent_queue_depth{state="ready"} 2.0' in response.text
    assert 'agent_queue_depth{state="delayed"} 1.0' in response.text
    assert "agent_worker_active_tasks 0.0" in response.text


async def test_metrics_endpoint_survives_redis_outage(metrics_api: MetricsApi) -> None:
    assert (await metrics_api.client.get("/metrics")).status_code == 200
    name = "agent_metrics_collector_errors_total"
    labels = {"collector": "queue"}
    before = sample_value(API_REGISTRY, name, labels)
    metrics_api.redis.connected = False

    response = await metrics_api.client.get("/metrics")

    assert response.status_code == 200
    assert 'agent_queue_depth{state="ready"} 2.0' in response.text
    assert sample_value(API_REGISTRY, name, labels) == before + 1


async def test_metrics_route_label_is_template_not_path(metrics_api: MetricsApi) -> None:
    name = "agent_http_requests_total"
    labels = {"method": "GET", "route": "/v1/tasks/{task_id}", "status": "422"}
    before = sample_value(API_REGISTRY, name, labels)
    for task_id in ("not-a-uuid", "also-not-a-uuid"):
        response = await metrics_api.client.get(f"/v1/tasks/{task_id}")
        assert response.status_code == 422

    assert sample_value(API_REGISTRY, name, labels) == before + 2
    body = (await metrics_api.client.get("/metrics")).text
    samples = [
        sample
        for metric in text_string_to_metric_families(body)
        for sample in metric.samples
        if sample.name == name
    ]
    assert sum(sample.labels == labels for sample in samples) == 1
    assert all("not-a-uuid" not in sample.labels["route"] for sample in samples)


async def test_metrics_is_idempotent_across_app_instances(settings: Settings) -> None:
    for _ in range(2):
        app = create_app(settings)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get("/metrics")).status_code == 200


def test_histogram_buckets_cover_job_timeout() -> None:
    assert TASK_DURATION_BUCKETS[-1] >= 300


@pytest.mark.parametrize("incoming", [None, "A" * 32, "invalid" * 8])
async def test_created_task_reuses_response_trace(
    metrics_api: MetricsApi, incoming: str | None
) -> None:
    headers = {"X-Trace-Id": incoming} if incoming is not None else {}
    response = await metrics_api.client.post("/v1/tasks", headers=headers, json={"input": "smoke"})
    assert response.status_code == 202, response.text
    trace = response.headers["X-Trace-Id"]
    assert len(trace) == 32
    assert UUID(trace).hex == trace.lower()
    if incoming == "A" * 32:
        assert trace == incoming
    assert response.json()["trace_id"] == trace
    async with metrics_api.db() as db:
        task = await db.get(Task, UUID(response.json()["id"]))
        assert task is not None
        assert task.trace_id == trace
