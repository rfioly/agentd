"""SSE 实时事件流测试。

重点验证四件容易写错的事：
1. 重连补发（Last-Event-ID → after_seq）不重不漏。
2. 终态发 stream_end 并关流，否则前端 EventSource 无限重连一个已完成的任务。
3. 帧格式符合 SSE 规范，尤其 `id:` 行——浏览器靠它记住重连位置。
4. 流内部不用请求作用域的 session（否则一条长连接占住一个连接池槽位）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from fakeredis.aioredis import FakeRedis
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.api import stream
from agentd.api.stream import _format, _walk, get_stream_sessionmaker
from agentd.config import Settings
from agentd.deps import get_db, get_task_queue, hash_api_key
from agentd.main import create_app
from agentd.models import ApiKey, Base, Event, Task, TaskStatus, Tenant
from agentd.schemas import EventOut

KEY = "stream-test-key"


def parse_frames(text: str) -> list[dict[str, Any]]:
    """把 SSE 文本切成帧。

    不引第三方 SSE 解析库：这个格式只有三种行需要关心（`id:` / `event:` /
    `data:`），自己写比拉依赖更容易看清断言失败时到底收到了什么。
    """
    frames: list[dict[str, Any]] = []
    for block in text.split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        frame: dict[str, Any] = {"data": None, "id": None, "event": None}
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = line[4:]
            elif line.startswith("event: "):
                frame["event"] = line[7:]
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:])
        frames.append(frame)
    return frames


def event_ids(frames: list[dict[str, Any]]) -> list[str]:
    return [f["id"] for f in frames if f["event"] == "task_event"]


@dataclass
class StreamApi:
    client: AsyncClient
    sessions: async_sessionmaker[AsyncSession]
    tenant: Tenant
    request_sessions: list[AsyncSession]


@pytest.fixture
async def stream_api(settings: Settings) -> AsyncIterator[StreamApi]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

        async with sessions.begin() as session:
            tenant = Tenant(name="Stream Tenant")
            session.add(tenant)
            await session.flush()
            session.add(
                ApiKey(
                    tenant_id=tenant.id,
                    key_hash=hash_api_key(settings.api_key_salt, KEY),
                    prefix=KEY[:12],
                )
            )

        request_sessions: list[AsyncSession] = []

        async def get_test_db() -> AsyncIterator[AsyncSession]:
            async with sessions() as session:
                request_sessions.append(session)
                yield session

        async with FakeRedis() as queue:

            def get_test_queue() -> FakeRedis:
                return queue

            def get_test_sessions() -> async_sessionmaker[AsyncSession]:
                return sessions

            app = create_app(settings)
            app.dependency_overrides[get_db] = get_test_db
            app.dependency_overrides[get_task_queue] = get_test_queue
            app.dependency_overrides[get_stream_sessionmaker] = get_test_sessions

            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                yield StreamApi(ac, sessions, tenant, request_sessions)
    finally:
        await engine.dispose()


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {KEY}"}


async def seed(
    sessions: async_sessionmaker[AsyncSession],
    tenant: Tenant,
    *,
    seqs: list[int],
    status: TaskStatus = TaskStatus.RUNNING,
) -> UUID:
    async with sessions.begin() as db:
        task = Task(
            id=uuid4(),
            tenant_id=tenant.id,
            input="hello",
            status=status,
            attempts=1,
            trace_id="0" * 32,
            created_at=datetime.now(UTC),
        )
        db.add(task)
        await db.flush()
        for seq in seqs:
            db.add(
                Event(
                    id=uuid4(),
                    task_id=task.id,
                    seq=seq,
                    type="status_change" if seq == 1 else "message",
                    payload={"seq": seq},
                    created_at=datetime.now(UTC),
                )
            )
        return task.id


# --- 纯函数层 ---------------------------------------------------------------


def test_format_emits_id_event_and_json_data() -> None:
    event = EventOut(
        id=uuid4(),
        task_id=uuid4(),
        seq=7,
        type="message",
        payload={"text": "中文不转义"},
        created_at=datetime.now(UTC),
    )
    frame = _format(event)

    assert frame.startswith("id: 7\n")
    assert "event: task_event\n" in frame
    assert frame.endswith("\n\n")
    # ensure_ascii=False 必须生效：转义成 \u4e2d 会让日志和抓包都不可读。
    assert "中文不转义" in frame
    assert "\\u4e2d" not in frame

    body = json.loads(frame.split("data: ", 1)[1].strip())
    assert body["seq"] == 7
    # created_at 要序列化成 ISO 字符串，不能是 Python repr。
    assert isinstance(body["created_at"], str)
    assert "T" in body["created_at"]


async def test_walk_replays_from_cursor_in_order(
    stream_api: StreamApi,
) -> None:
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=[1, 2, 3, 4, 5])

    collected = [e.seq async for e in _walk(stream_api.sessions, task_id, 2)]
    assert collected == [3, 4, 5]

    assert [e.seq async for e in _walk(stream_api.sessions, task_id, 5)] == []


async def test_walk_pages_through_more_than_one_batch(stream_api: StreamApi) -> None:
    """一批 500 条，651 条必须跨两页。

    不分页的话，长任务断线重连只拿得到前 500 条，剩下的永远补不上，
    而前端不会报错——只是事件看起来「跳过了」。
    """
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=list(range(1, 652)))

    seqs = [e.seq async for e in _walk(stream_api.sessions, task_id, 0)]
    assert len(seqs) == 651
    assert seqs == list(range(1, 652))


# --- HTTP 层 ---------------------------------------------------------------


async def test_stream_replays_history_then_ends(stream_api: StreamApi) -> None:
    task_id = await seed(
        stream_api.sessions, stream_api.tenant, seqs=[1, 2, 3], status=TaskStatus.SUCCEEDED
    )

    async with stream_api.client.stream(
        "GET", f"/v1/tasks/{task_id}/stream", headers=auth()
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        # 没有这一条 nginx 会缓冲，前端只在任务结束后一次性收到全部事件。
        assert response.headers["x-accel-buffering"] == "no"
        body = "".join([chunk async for chunk in response.aiter_text()])

    frames = parse_frames(body)
    assert event_ids(frames) == ["1", "2", "3"]
    assert frames[-1]["event"] == "stream_end"


async def test_stream_resumes_after_last_event_id(stream_api: StreamApi) -> None:
    """带 Last-Event-ID 时只补后面的事件。

    这是断线续传的核心。不生效的话用户每次重连都从头收一遍，
    前端要么重复渲染，要么得自己写去重。
    """
    task_id = await seed(
        stream_api.sessions, stream_api.tenant, seqs=[1, 2, 3, 4], status=TaskStatus.SUCCEEDED
    )

    async with stream_api.client.stream(
        "GET",
        f"/v1/tasks/{task_id}/stream",
        headers={**auth(), "Last-Event-ID": "2"},
    ) as response:
        body = "".join([chunk async for chunk in response.aiter_text()])

    assert event_ids(parse_frames(body)) == ["3", "4"]


async def test_stream_picks_up_events_written_while_connected(
    stream_api: StreamApi,
) -> None:
    """连上之后写入的事件必须能收到，并且终态帧不会被截掉。

    这条测的是实时循环本身：任务先 RUNNING，连上后补一条事件并置为
    SUCCEEDED，流应该在 0.5 秒轮询内发现并推完 stream_end。
    """
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=[1])

    async def finish() -> None:
        await asyncio.sleep(0.2)
        async with stream_api.sessions.begin() as db:
            db.add(
                Event(
                    id=uuid4(),
                    task_id=task_id,
                    seq=2,
                    type="status_change",
                    payload={"status": "succeeded"},
                    created_at=datetime.now(UTC),
                )
            )
            task = await db.get(Task, task_id)
            assert task is not None
            task.status = TaskStatus.SUCCEEDED
            task.finished_at = datetime.now(UTC)

    writer = asyncio.create_task(finish())
    try:
        async with stream_api.client.stream(
            "GET", f"/v1/tasks/{task_id}/stream", headers=auth()
        ) as response:
            assert response.status_code == 200
            body = "".join([chunk async for chunk in response.aiter_text()])
    finally:
        await writer

    frames = parse_frames(body)
    assert event_ids(frames) == ["1", "2"]
    assert frames[-1]["event"] == "stream_end"


async def test_stream_rejects_bad_last_event_id(stream_api: StreamApi) -> None:
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=[1])

    response = await stream_api.client.get(
        f"/v1/tasks/{task_id}/stream",
        headers={**auth(), "Last-Event-ID": "not-a-number"},
    )
    assert response.status_code == 400


async def test_stream_hides_other_tenants_tasks(stream_api: StreamApi) -> None:
    """跨租户必须 404 而不是 403。

    403 等于告诉对方「这个 id 存在但不是你的」，可以被用来枚举别家的任务量。
    """
    async with stream_api.sessions.begin() as db:
        other = Tenant(name="intruder", quota_concurrent=1, quota_daily=1, rate_limit_rps=1)
        db.add(other)
        await db.flush()
        other_id = other.id

    other_tenant = Tenant(id=other_id, name="intruder")
    task_id = await seed(stream_api.sessions, other_tenant, seqs=[1], status=TaskStatus.SUCCEEDED)

    response = await stream_api.client.get(f"/v1/tasks/{task_id}/stream", headers=auth())
    assert response.status_code == 404


async def test_stream_requires_api_key(stream_api: StreamApi) -> None:
    task_id = await seed(
        stream_api.sessions, stream_api.tenant, seqs=[1], status=TaskStatus.SUCCEEDED
    )

    response = await stream_api.client.get(f"/v1/tasks/{task_id}/stream")
    assert response.status_code == 401


async def test_stream_unknown_task_is_404(stream_api: StreamApi) -> None:
    response = await stream_api.client.get(f"/v1/tasks/{uuid4()}/stream", headers=auth())
    assert response.status_code == 404


async def finish_task(stream_api: StreamApi, task_id: UUID) -> None:
    now = datetime.now(UTC)
    async with stream_api.sessions.begin() as db:
        task = await db.get(Task, task_id)
        assert task is not None
        task.status = TaskStatus.SUCCEEDED
        task.finished_at = now
        db.add(
            Event(task_id=task_id, seq=2, type="status_changed", payload={"status": "succeeded"})
        )


@pytest.mark.parametrize("finish_on_status_check", [1, 2])
async def test_stream_drains_terminal_event_after_check(
    stream_api: StreamApi, monkeypatch: pytest.MonkeyPatch, finish_on_status_check: int
) -> None:
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=[1])
    status = stream._status
    checks = 0

    async def status_after_commit(maker, requested_id):
        nonlocal checks
        checks += 1
        if checks == finish_on_status_check:
            await finish_task(stream_api, task_id)
        return await status(maker, requested_id)

    monkeypatch.setattr(stream, "_status", status_after_commit)
    response = await stream_api.client.get(f"/v1/tasks/{task_id}/stream", headers=auth())
    frames = parse_frames(response.text)
    assert event_ids(frames) == ["1", "2"]
    assert frames[-1]["event"] == "stream_end"


@pytest.mark.parametrize(
    "fault", ["create", "subscribe", "subscribe_timeout", "listen", "listen_timeout"]
)
async def test_stream_polls_database_when_redis_loses_subscription(
    stream_api: StreamApi, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    task_id = await seed(stream_api.sessions, stream_api.tenant, seqs=[1])
    reached_fault = asyncio.Event()
    committed = asyncio.Event()
    close_calls = 0
    fetch = stream._fetch

    class BrokenPubSub:
        async def subscribe(self, channel):
            if fault in {"subscribe", "subscribe_timeout"}:
                reached_fault.set()
                if fault == "subscribe_timeout":
                    await asyncio.Event().wait()
                raise RedisError("injected subscription error")

        async def get_message(self, **kwargs):
            reached_fault.set()
            if fault == "listen_timeout":
                await asyncio.Event().wait()
            raise RedisError("injected listener error")

        async def aclose(self):
            nonlocal close_calls
            close_calls += 1

    def pubsub(self):
        if fault == "create":
            reached_fault.set()
            raise RedisError("injected pubsub creation error")
        return BrokenPubSub()

    async def write():
        await reached_fault.wait()
        await finish_task(stream_api, task_id)
        committed.set()

    async def fetch_after_commit(maker, requested_id, after_seq):
        # The in-memory SQLite fixture shares one connection among all sessions.
        if reached_fault.is_set():
            await committed.wait()
        return await fetch(maker, requested_id, after_seq)

    monkeypatch.setattr(FakeRedis, "pubsub", pubsub)
    monkeypatch.setattr(stream, "_fetch", fetch_after_commit)
    monkeypatch.setattr(stream, "REDIS_BUDGET", 0.08)
    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        group.create_task(write())
        response = await stream_api.client.get(f"/v1/tasks/{task_id}/stream", headers=auth())

    assert response.status_code == 200
    frames = parse_frames(response.text)
    assert event_ids(frames) == ["1", "2"]
    assert frames[-1]["event"] == "stream_end"
    assert close_calls == (0 if fault == "create" else 1)


async def test_stream_releases_auth_transaction_before_yielding(
    stream_api: StreamApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = await seed(
        stream_api.sessions, stream_api.tenant, seqs=[1], status=TaskStatus.SUCCEEDED
    )
    event_source = stream._event_source

    async def after_auth_cleanup(*args, **kwargs):
        [authorization_session] = stream_api.request_sessions
        assert not authorization_session.in_transaction()
        async for frame in event_source(*args, **kwargs):
            yield frame

    monkeypatch.setattr(stream, "_event_source", after_auth_cleanup)
    response = await stream_api.client.get(f"/v1/tasks/{task_id}/stream", headers=auth())
    assert response.status_code == 200


async def test_stream_keeps_cursor_within_database_integer_range(
    stream_api: StreamApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_id = await seed(
        stream_api.sessions, stream_api.tenant, seqs=[1], status=TaskStatus.SUCCEEDED
    )
    fetch = stream._fetch

    async def fetch_bounded(maker, requested_id, after_seq):
        assert after_seq == 2**31 - 1
        return await fetch(maker, requested_id, after_seq)

    monkeypatch.setattr(stream, "_fetch", fetch_bounded)
    response = await stream_api.client.get(
        f"/v1/tasks/{task_id}/stream",
        headers={**auth(), "Last-Event-ID": str(2**31)},
    )
    assert response.status_code == 200
    assert event_ids(parse_frames(response.text)) == []
