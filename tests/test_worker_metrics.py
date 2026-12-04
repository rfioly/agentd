"""Regression coverage for worker-side metric producers."""

from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from docker.errors import APIError, ImageNotFound, NotFound
from fakeredis.aioredis import FakeRedis
from prometheus_client import generate_latest, start_http_server
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.agent import loop as agent_loop
from agentd.agent.llm import LLMResponse, ToolCall
from agentd.agent.loop import _execute_call, _noop_emit, run_agent
from agentd.agent.registry import ToolRegistry
from agentd.config import Settings
from agentd.core.metrics import WORKER_REGISTRY
from agentd.models import Base, Event, Task, TaskStatus, Tenant
from agentd.queue import cancel_key
from agentd.sandbox.docker_sandbox import DockerSandbox, SandboxUnavailable
from agentd.sandbox.limits import SandboxLimits
from agentd.tools.base import ToolContext
from agentd.worker import settings as worker_settings
from agentd.worker import tasks as worker_tasks


def _sample(name: str, **labels: str) -> float:
    for family in text_string_to_metric_families(generate_latest(WORKER_REGISTRY).decode()):
        for sample in family.samples:
            if sample.name == name and sample.labels == labels:
                return sample.value
    return 0.0


@pytest.fixture
async def worker_db() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _queued_task(maker: async_sessionmaker[AsyncSession]) -> Task:
    async with maker.begin() as db:
        tenant = Tenant(name="test-tenant", quota_concurrent=1)
        db.add(tenant)
        await db.flush()
        task = Task(tenant_id=tenant.id, input="test input", trace_id=uuid4().hex)
        db.add(task)
        await db.flush()
        return task


@pytest.mark.parametrize("cancel_after_claim", [False, True])
async def test_terminal_transition_increments_tasks_total(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    cancel_after_claim: bool,
) -> None:
    task = await _queued_task(worker_db)
    expected = TaskStatus.CANCELLED if cancel_after_claim else TaskStatus.SUCCEEDED
    label = {"status": expected.value}
    before_terminal = _sample("agent_tasks_total", **label)
    before_duration = _sample("agent_task_duration_seconds_count", **label)
    async with FakeRedis() as queue:
        outcome, running = await worker_tasks._claim(worker_db, queue, task.id, None)
        assert outcome == worker_tasks.ClaimOutcome.RUN and running is not None
        if cancel_after_claim:
            await queue.set(cancel_key(task.id), "1")

        async def check_publish(_queue: object, event: Event) -> None:
            async with worker_db() as db:
                persisted = await db.get(Task, task.id)
                assert persisted is not None and persisted.status == expected
            assert event.payload["status"] == expected.value
            assert _sample("agent_tasks_total", **label) == before_terminal + 1

        monkeypatch.setattr(worker_tasks, "publish_event", check_publish)
        await worker_tasks._finish(worker_db, queue, running, TaskStatus.SUCCEEDED)
        # Redelivered finishes must leave the metrics unchanged.
        await worker_tasks._finish(worker_db, queue, running, TaskStatus.SUCCEEDED)
    assert _sample("agent_tasks_total", **label) == before_terminal + 1
    assert _sample("agent_task_duration_seconds_count", **label) == before_duration + 1


async def test_cancelled_pending_task_does_not_count_as_running_attempt(
    worker_db: async_sessionmaker[AsyncSession],
) -> None:
    task = await _queued_task(worker_db)
    before = _sample("agent_tasks_total", status="cancelled")
    async with FakeRedis() as queue:
        await queue.set(cancel_key(task.id), "1")
        outcome, claimed = await worker_tasks._claim(worker_db, queue, task.id, None)
    assert outcome == worker_tasks.ClaimOutcome.SKIP and claimed is None
    assert _sample("agent_tasks_total", status="cancelled") == before


async def test_tool_outcome_labels(tmp_path: Path) -> None:
    labels = {"tool": "nope", "status": "unknown_tool"}
    before = _sample("agent_tool_calls_total", **labels)
    duration_before = _sample("agent_tool_duration_seconds_count", tool="nope")
    ctx = ToolContext(task_id="unit-task", trace_id="unit-trace", workdir=tmp_path)
    call = ToolCall(id="unknown-call", name="nope", arguments={})
    await _execute_call(call, ToolRegistry(), ctx, _noop_emit)
    assert _sample("agent_tool_calls_total", **labels) == before + 1
    assert _sample("agent_tool_duration_seconds_count", tool="nope") == duration_before + 1


@pytest.mark.parametrize("failed", [False, True])
async def test_llm_call_count_and_duration(tmp_path: Path, failed: bool) -> None:
    outcome = "error" if failed else "ok"
    before_count = _sample("agent_llm_calls_total", outcome=outcome)
    before_duration = _sample("agent_llm_duration_seconds_count", outcome=outcome)

    class TestLLM:
        async def chat(self, *_: object) -> LLMResponse:
            if failed:
                raise RuntimeError("provider failed")
            return LLMResponse(content="sample")

    ctx = ToolContext(task_id="unit-task", trace_id="unit-trace", workdir=tmp_path)
    if failed:
        with pytest.raises(RuntimeError, match="provider failed"):
            await run_agent("sample", ToolRegistry(), TestLLM(), ctx)
    else:
        assert await run_agent("sample", ToolRegistry(), TestLLM(), ctx) == "sample"
    assert _sample("agent_llm_calls_total", outcome=outcome) == before_count + 1
    assert _sample("agent_llm_duration_seconds_count", outcome=outcome) == before_duration + 1


@pytest.mark.parametrize(
    ("fail_at", "expected"),
    [("create", "unavailable"), ("start", "failed"), ("wait", "started")],
)
async def test_sandbox_records_start_outcome_once(
    tmp_path: Path, fail_at: str, expected: str
) -> None:
    labels = ("unavailable", "failed", "started")
    before = {label: _sample("agent_sandbox_starts_total", outcome=label) for label in labels}
    client = Mock()
    client.containers.get.side_effect = NotFound("nothing to clean up")
    container = client.containers.create.return_value
    if fail_at == "create":
        client.containers.create.side_effect = ImageNotFound("test image missing")
    elif fail_at == "start":
        container.start.side_effect = APIError("test start failed")
    else:
        container.wait.side_effect = APIError("test wait failed after start")
    sandbox = DockerSandbox(client, worker_id="unit-worker")
    with pytest.raises(SandboxUnavailable):
        await sandbox.run(
            "echo ok", tmp_path, SandboxLimits(), task_id="unit-task", trace_id="unit-trace"
        )
    for label in labels:
        assert _sample("agent_sandbox_starts_total", outcome=label) - before[label] == (
            1 if label == expected else 0
        )


async def test_unknown_tool_labels_have_bounded_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_loop, "_MAX_UNKNOWN_TOOL_LABELS", 1)
    monkeypatch.setattr(agent_loop, "_unknown_tool_labels", {"unit-previous-name"})
    labels = {"tool": "unknown", "status": "unknown_tool"}
    before = _sample("agent_tool_calls_total", **labels)
    ctx = ToolContext(task_id="unit-task", trace_id="unit-trace", workdir=tmp_path)
    call = ToolCall(id="overflow-call", name="unit-untracked-name", arguments={})
    await _execute_call(call, ToolRegistry(), ctx, _noop_emit)
    assert _sample("agent_tool_calls_total", **labels) == before + 1
    assert _sample("agent_tool_calls_total", tool=call.name, status="unknown_tool") == 0


@pytest.mark.parametrize("metrics_port", [0, 9102])
async def test_worker_metrics_exporter_lifecycle(
    worker_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    metrics_port: int,
) -> None:
    settings = Settings(worker_metrics_port=metrics_port)
    dispose = AsyncMock()
    monkeypatch.setattr(worker_settings, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_settings, "configure_logging", Mock())
    monkeypatch.setattr(worker_settings, "init_engine", lambda _settings: worker_db.kw["bind"])
    monkeypatch.setattr(worker_settings, "get_sessionmaker", lambda: worker_db)
    monkeypatch.setattr(worker_settings, "create_worker_sandbox", Mock())
    monkeypatch.setattr(worker_settings, "reconcile_tasks", AsyncMock())
    monkeypatch.setattr(worker_settings, "dispose_all", dispose)

    def start_on_free_port(port, *, addr, registry):
        assert port == settings.worker_metrics_port == 9102
        assert addr == settings.worker_metrics_host == "127.0.0.1"
        assert registry is WORKER_REGISTRY
        return start_http_server(0, addr=addr, registry=registry)

    start_exporter = Mock(side_effect=start_on_free_port)
    monkeypatch.setattr(worker_settings, "start_http_server", start_exporter)
    ctx = {}
    try:
        await worker_settings.startup(ctx)
        if metrics_port:
            server, thread = ctx["metrics_server"]
            host, port = server.server_address
            async with httpx.AsyncClient() as client:
                response = await client.get(f"http://{host}:{port}/metrics")
                assert response.status_code == 200
                assert "# TYPE agent_tasks_total counter" in response.text
            start_exporter.assert_called_once()
        else:
            assert "metrics_server" not in ctx
            start_exporter.assert_not_called()
    finally:
        await worker_settings.shutdown(ctx)
    assert "metrics_server" not in ctx
    dispose.assert_awaited_once()
    if metrics_port:
        assert server.socket.fileno() == -1
        assert not thread.is_alive()
