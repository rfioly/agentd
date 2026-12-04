"""ARQ worker settings and resource lifecycle."""

import json
from typing import Any, ClassVar

from arq import cron
from arq.connections import RedisSettings

from ..config import get_settings
from ..core.logging import configure_logging
from ..db import dispose_all, get_sessionmaker, init_engine
from ..queue import JOB_TIMEOUT, serialize_job
from .tasks import enqueue_pending_tasks, recover_stale_tasks, run_agent_task


async def reconcile_tasks(ctx: dict[str, Any]) -> None:
    await recover_stale_tasks(ctx["db"])
    await enqueue_pending_tasks(ctx)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=True)
    init_engine(settings)
    ctx["db"] = get_sessionmaker()
    await reconcile_tasks(ctx)


async def shutdown(ctx: dict[str, Any]) -> None:
    await dispose_all()


class WorkerSettings:
    functions: ClassVar = [run_agent_task]
    cron_jobs: ClassVar = [cron(reconcile_tasks, second={0, 15, 30, 45})]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    job_serializer = staticmethod(serialize_job)
    job_deserializer = staticmethod(json.loads)
    job_timeout = JOB_TIMEOUT
    keep_result = 0
    on_startup = startup
    on_shutdown = shutdown
