"""SSE 实时事件流。

为什么是 SSE 而不是 WebSocket：

1. 这个流是纯单向的（服务端推、客户端收），WS 的双向通道一半用不上。
2. 浏览器重连时**自动带上 `Last-Event-ID: <最后收到的 id>`**，服务端把它当
   `after_seq` 直接补发即可。WS 要自己维护「重连到哪了」的状态机，
   那是这一层最容易出 bug 的地方。
3. 走普通 HTTP，反代 / CORS / 鉴权头全部复用现有机制，不需要额外为 WS 开路径。

可靠性模型（这点必须写清，否则会误以为 Redis 是唯一来源）：

    PostgreSQL 是权威回放源，Redis pub/sub 只是「唤醒信号」。
    Redis 里只有 seq/type/payload，没有 Event.id 和 created_at；直接转发会让
    客户端收到两种形状的数据，前端类型守卫会分裂。所以 Redis 消息只用来
    「立刻触发一次 DB 查询」，帧内容永远从 DB 取。这样 Redis 挂掉只是延迟变大，
    不会丢事件、也不会格式不一致。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from redis.asyncio.client import PubSub
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import Settings
from ..core.logging import get_logger
from ..db import get_sessionmaker
from ..deps import CurrentTenant, Db, TaskQueue
from ..models import Event, Task, TaskStatus
from ..queue import REDIS_BUDGET
from ..schemas import EventOut

log = get_logger(__name__)
router = APIRouter(prefix="/v1/tasks", tags=["tasks"])

TERMINAL = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMEOUT}
)

BATCH = 500
"""单次回放上限。长任务断线重连可能要补上千条，必须分页，
否则一次查询把整个事件表读进内存，任务越长越慢。"""

POLL_INTERVAL = 0.5
"""没有事件时的最长等待。pubsub 的 timeout 用它当「可被打断的 sleep」。"""


@dataclass(frozen=True, slots=True)
class StreamLimits:
    keepalive_s: float
    budget_s: float


def get_stream_limits(request: Request) -> StreamLimits:
    """从 app.state 取配置。

    不直接用 `Settings` 当依赖：`Settings` 是 pydantic model 不是可调用对象，
    FastAPI 会把它当 query 参数模型解析，于是每个请求都试图从 URL 里
    读 database_url，行为非常诡异。
    """
    settings: Settings = request.app.state.settings
    return StreamLimits(keepalive_s=settings.stream_keepalive_s, budget_s=settings.stream_budget_s)


def get_stream_sessionmaker() -> async_sessionmaker[AsyncSession]:
    """流内部用的 session 工厂，独立成一个依赖是为了能在测试里替换。

    流开始前释放鉴权用的 Db。回放和轮询各自使用短会话，让空闲流不占连接。
    """
    return get_sessionmaker()


StreamConfig = Annotated[StreamLimits, Depends(get_stream_limits)]
StreamSessions = Annotated[async_sessionmaker[AsyncSession], Depends(get_stream_sessionmaker)]


def _format(event: EventOut) -> str:
    """SSE 帧。

    `id:` 是重连的关键——浏览器记下它，下次连自动放进 Last-Event-ID 头。
    用 seq 而不是 Event.id（UUID），因为 seq 是本任务内单调递增的整数，
    可以直接当 SQL 的 `> after_seq` 用，不需要额外索引。
    """
    body = json.dumps(event.model_dump(mode="json"), ensure_ascii=False)
    return f"id: {event.seq}\nevent: task_event\ndata: {body}\n\n"


async def _fetch(
    maker: async_sessionmaker[AsyncSession], task_id: UUID, after_seq: int
) -> list[EventOut]:
    async with maker() as db:
        rows = (
            await db.scalars(
                select(Event)
                .where(Event.task_id == task_id, Event.seq > after_seq)
                .order_by(Event.seq.asc())
                .limit(BATCH)
            )
        ).all()
        return [EventOut.model_validate(row) for row in rows]


async def _walk(
    maker: async_sessionmaker[AsyncSession],
    task_id: UUID,
    after_seq: int,
    *,
    deadline: float | None = None,
) -> AsyncIterator[EventOut]:
    """按 seq 升序吐出所有 seq > after_seq 的事件，自动分页。"""
    cursor = after_seq
    while True:
        async with asyncio.timeout_at(deadline):
            batch = await _fetch(maker, task_id, cursor)
        if not batch:
            return
        for event in batch:
            yield event
        cursor = batch[-1].seq
        if len(batch) < BATCH:
            return


async def _status(maker: async_sessionmaker[AsyncSession], task_id: UUID) -> TaskStatus | None:
    async with maker() as db:
        return await db.scalar(select(Task.status).where(Task.id == task_id))


async def _close(stream: object) -> None:
    """兼容 redis-py 3/4/5 的关闭方法名。"""
    for name in ("aclose", "close"):
        closer = getattr(stream, name, None)
        if closer is None:
            continue
        try:
            result = closer()
            if asyncio.iscoroutine(result):
                with CancelScope(shield=True):
                    async with asyncio.timeout(REDIS_BUDGET):
                        await result
        except (RedisError, OSError):
            pass
        return


async def _subscribe(queue: TaskQueue, task_id: UUID, deadline: float) -> PubSub | None:
    pubsub: PubSub | None = None
    try:
        async with asyncio.timeout_at(deadline):
            pubsub = queue.pubsub()
            await pubsub.subscribe(f"task:{task_id}")
    except asyncio.CancelledError:
        if pubsub is not None:
            await _close(pubsub)
        raise
    except (RedisError, OSError):
        log.warning("sse_pubsub_unavailable", task_id=str(task_id))
        if pubsub is not None:
            await _close(pubsub)
        return None
    return pubsub


async def _event_source(
    request: Request,
    maker: async_sessionmaker[AsyncSession],
    queue: TaskQueue,
    task_id: UUID,
    start_after: int,
    limits: StreamLimits,
) -> AsyncIterator[str]:
    """Replay committed events, using Redis only to wake up database polling."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limits.budget_s
    last_seq = start_after
    last_write = loop.time()
    pubsub: PubSub | None = None
    attempted_subscription = False

    try:
        while loop.time() < deadline and not await request.is_disconnected():
            async for event in _walk(maker, task_id, last_seq, deadline=deadline):
                last_seq = event.seq
                last_write = loop.time()
                yield _format(event)

            async with asyncio.timeout_at(deadline):
                status = await _status(maker, task_id)
            if status in TERMINAL:
                # The terminal transaction may have committed just after the preceding query.
                async for event in _walk(maker, task_id, last_seq, deadline=deadline):
                    yield _format(event)
                yield "event: stream_end\ndata: {}\n\n"
                return

            if not attempted_subscription:
                attempted_subscription = True
                pubsub = await _subscribe(queue, task_id, min(deadline, loop.time() + REDIS_BUDGET))
                # Immediately replay anything committed while setting up the subscription.
                continue

            if loop.time() - last_write >= limits.keepalive_s:
                last_write = loop.time()
                yield ": keepalive\n\n"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            wait = min(POLL_INTERVAL, remaining)
            if pubsub is None:
                await asyncio.sleep(wait)
                continue
            try:
                async with asyncio.timeout(min(REDIS_BUDGET, remaining)):
                    await pubsub.get_message(ignore_subscribe_messages=True, timeout=wait)
            except (RedisError, OSError):
                log.warning("sse_pubsub_unavailable", task_id=str(task_id))
                await _close(pubsub)
                pubsub = None
    except TimeoutError:
        # Budget expiry is EOF. A reconnect can continue from the last committed frame.
        return
    finally:
        if pubsub is not None:
            await _close(pubsub)


@router.get("/{task_id}/stream")
async def stream_task_events(
    task_id: UUID,
    request: Request,
    tenant: CurrentTenant,
    db: Db,
    queue: TaskQueue,
    limits: StreamConfig,
    maker: StreamSessions,
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    """Server-Sent Events 实时推送。

    鉴权沿用 Bearer token（`CurrentTenant` 依赖）。注意：浏览器的原生
    `new EventSource(url)` 不支持自定义请求头，所以前端必须用
    `fetch` + `ReadableStream` 手动解析 SSE 帧（见 web/src/api/sse.ts）。
    不把 key 放 query 参数：那会进反代访问日志和浏览器历史。
    """
    owned = await db.scalar(select(Task.id).where(Task.tenant_id == tenant.id, Task.id == task_id))
    if owned is None:
        # 用 404 而不是 403：403 等于告诉对方「这个 id 存在但不是你的」，
        # 可以被用来枚举别家有多少任务。
        raise HTTPException(404, "Task not found")

    start_after = 0
    if last_event_id:
        try:
            start_after = min(max(int(last_event_id), 0), 2**31 - 1)
        except ValueError:
            raise HTTPException(400, "Invalid Last-Event-ID") from None

    # FastAPI versions in our supported range may keep yield dependencies alive
    # until the response finishes. This session has only done authentication reads.
    await db.close()
    return StreamingResponse(
        _event_source(request, maker, queue, task_id, start_after, limits),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # nginx 默认缓冲 text/event-stream，不关掉前端会一次性收到全部事件，
            # 看起来像「实时推送不工作」。
            "X-Accel-Buffering": "no",
        },
    )
