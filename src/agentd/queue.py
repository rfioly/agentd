"""ARQ submission and cancellation keys shared by the API and worker."""

import json
from typing import Any
from uuid import UUID

from arq.connections import ArqRedis
from redis.asyncio import ConnectionPool

from .config import Settings

JOB_TIMEOUT = 300
CANCEL_TTL = 900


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
