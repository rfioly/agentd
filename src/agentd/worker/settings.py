"""ARQ worker settings and resource lifecycle."""

import asyncio
import json
from typing import Any, ClassVar

from arq import cron
from arq.connections import ArqRedis, RedisSettings
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..config import get_settings
from ..core.logging import configure_logging, get_logger
from ..db import dispose_all, get_sessionmaker, init_engine
from ..queue import JOB_TIMEOUT, publish_event, serialize_job
from ..sandbox.docker_sandbox import DockerSandbox, SandboxUnavailable
from ..sandbox.quota import WorkspaceQuotaManager
from ..tools.sandboxed import create_worker_sandbox
from .tasks import enqueue_pending_tasks, recover_stale_tasks, run_agent_task
from .workspaces import reap_abandoned_workspaces

log = get_logger(__name__)


async def reconcile_tasks(ctx: dict[str, Any]) -> None:
    maker: async_sessionmaker[AsyncSession] = ctx["db"]
    queue: ArqRedis = ctx["redis"]
    for event in await recover_stale_tasks(maker):
        await publish_event(queue, event)
    await enqueue_pending_tasks(ctx)
    manager: WorkspaceQuotaManager | None = ctx.get("workspace_manager")
    sandbox: DockerSandbox | None = ctx.get("sandbox")
    if manager is not None and sandbox is not None:
        await reap_abandoned_workspaces(manager, sandbox)


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    configure_logging(settings.log_level, json_output=True)
    init_engine(settings)
    maker = get_sessionmaker()
    ctx["db"] = maker
    ctx["workspace_manager"] = WorkspaceQuotaManager(
        settings.workspace_quota_root,
        block_mb=settings.workspace_disk_mb,
        sessionmaker=maker,
        inode_limit=settings.workspace_inode_limit,
    )
    ctx["workspace_disk_mb"] = settings.workspace_disk_mb
    ctx["require_workspace_quota"] = settings.require_workspace_quota
    sandbox = create_worker_sandbox()
    ctx["sandbox"] = sandbox
    try:
        removed = await asyncio.to_thread(sandbox.cleanup_orphans)
    except SandboxUnavailable as exc:
        log.warning("sandbox_cleanup_unavailable", reason=str(exc))
    else:
        log.info("sandbox_orphan_cleanup", removed=removed)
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
