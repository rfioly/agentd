"""Tenant rate and daily task limits on task submission."""

import asyncio
from datetime import UTC, datetime, timedelta
from math import ceil
from time import time

from arq.connections import ArqRedis
from fastapi import HTTPException
from prometheus_client import Counter
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.logging import get_logger
from ..models import Task, Tenant
from ..queue import REDIS_BUDGET

log = get_logger(__name__)
quota_rejections = Counter(
    "agent_quota_rejections_total",
    "Rejected task submissions and deferred claims",
    ["reason"],
)


async def enforce_rate_limit(queue: ArqRedis, tenant: Tenant) -> None:
    key = f"rl:{tenant.id}:{int(time())}"
    try:
        async with asyncio.timeout(REDIS_BUDGET):
            async with queue.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, 2)
                count, _ = await pipe.execute()
    except (RedisError, OSError):
        log.warning("rate_limit_unavailable", tenant_id=str(tenant.id))
        return

    if int(count) > tenant.rate_limit_rps:
        quota_rejections.labels(reason="rate").inc()
        raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": "1"})


async def enforce_daily_quota(db: AsyncSession, tenant: Tenant) -> datetime:
    """Check today's quota and hold the tenant lock through the caller's commit."""
    limit = (
        await db.execute(
            select(Tenant.quota_daily).where(Tenant.id == tenant.id).with_for_update()
        )
    ).scalar_one()

    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    used = await db.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.tenant_id == tenant.id, Task.created_at >= start, Task.created_at < end)
    )
    if (used or 0) >= limit:
        quota_rejections.labels(reason="daily").inc()
        retry_after = ceil((end - now).total_seconds())
        raise HTTPException(
            429,
            f"Daily task quota exhausted ({limit})",
            headers={"Retry-After": str(max(retry_after, 1))},
        )
    return now
