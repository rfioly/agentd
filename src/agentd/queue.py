"""ARQ submission and cancellation keys shared by the API and worker."""

import asyncio
import json
from typing import Any
from uuid import UUID

from arq.connections import ArqRedis
from redis.asyncio import ConnectionPool
from redis.exceptions import RedisError

from .config import Settings
from .core.logging import get_logger
from .models import Event

JOB_TIMEOUT = 300
CANCEL_TTL = 900
REDIS_BUDGET = 2
log = get_logger(__name__)


def serialize_job(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode()


def create_task_queue(settings: Settings) -> ArqRedis:
    return ArqRedis(
        pool_or_conn=ConnectionPool.from_url(settings.redis_url, socket_connect_timeout=2),
        job_serializer=serialize_job,
        job_deserializer=json.loads,
    )


def job_id(task_id: UUID, attempts: int) -> str:
    return f"{task_id}:{attempts}"


async def enqueue_task(queue: ArqRedis, task_id: UUID, attempts: int) -> None:
    await queue.enqueue_job("run_agent_task", str(task_id), _job_id=job_id(task_id, attempts))


def cancel_key(task_id: UUID) -> str:
    return f"cancel:{task_id}"


async def publish_event(queue: ArqRedis, event: Event) -> None:
    """Broadcast a committed event. PostgreSQL remains the replay source."""
    message = json.dumps(
        {"seq": event.seq, "type": event.type, "payload": event.payload},
        ensure_ascii=False,
    )
    try:
        async with asyncio.timeout(REDIS_BUDGET):
            await queue.publish(f"task:{event.task_id}", message)
    except (RedisError, OSError):
        log.warning("task_event_publish_failed", task_id=str(event.task_id), seq=event.seq)


async def is_cancel_requested(queue: ArqRedis, task_id: UUID) -> bool:
    try:
        async with asyncio.timeout(REDIS_BUDGET):
            return bool(await queue.get(cancel_key(task_id)))
    except (RedisError, OSError):
        log.warning("task_cancel_check_failed", task_id=str(task_id))
        return False
