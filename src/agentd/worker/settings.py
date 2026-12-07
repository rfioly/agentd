"""ARQ worker settings and resource lifecycle."""

import asyncio
import json
from threading import Thread
from typing import Any, ClassVar
from wsgiref.simple_server import WSGIServer

from arq import cron
from arq.connections import ArqRedis, RedisSettings
from prometheus_client import start_http_server
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..agent.openai_llm import OpenAICompatibleLLM
from ..config import get_settings
from ..core.logging import configure_logging, get_logger
from ..core.metrics import WORKER_REGISTRY, slow_queries_worker
from ..core.slow_query import install_slow_query_logging
from ..db import dispose_all, get_sessionmaker, init_engine
from ..queue import JOB_TIMEOUT, publish_event, serialize_job
from ..sandbox.docker_sandbox import DockerSandbox, SandboxUnavailable
from ..sandbox.quota import WorkspaceQuotaManager
from ..tools.sandboxed import create_worker_sandbox
from .llm_factory import build_worker_llm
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
    engine = init_engine(settings)
    install_slow_query_logging(engine, slow_queries_worker, settings.slow_query_ms)
    maker = get_sessionmaker()
    ctx["db"] = maker
    ctx["settings"] = settings
    ctx["workspace_manager"] = WorkspaceQuotaManager(
        settings.workspace_quota_root,
        block_mb=settings.workspace_disk_mb,
        sessionmaker=maker,
        inode_limit=settings.workspace_inode_limit,
    )
    ctx["workspace_disk_mb"] = settings.workspace_disk_mb
    ctx["require_workspace_quota"] = settings.require_workspace_quota
    if "llm" not in ctx:
        ctx["llm"] = build_worker_llm(settings)
    ctx.setdefault("llm_max_turns", settings.llm_max_turns)
    ctx.setdefault("llm_max_task_tokens", settings.llm_max_task_tokens)
    sandbox = create_worker_sandbox()
    ctx["sandbox"] = sandbox
    try:
        removed = await asyncio.to_thread(sandbox.cleanup_orphans)
    except SandboxUnavailable as exc:
        log.warning("sandbox_cleanup_unavailable", reason=str(exc))
    else:
        log.info("sandbox_orphan_cleanup", removed=removed)
    await reconcile_tasks(ctx)
    if settings.worker_metrics_port and "metrics_server" not in ctx:
        ctx["metrics_server"] = start_http_server(
            settings.worker_metrics_port,
            addr=settings.worker_metrics_host,
            registry=WORKER_REGISTRY,
        )
        log.info(
            "worker_metrics_server",
            host=settings.worker_metrics_host,
            port=settings.worker_metrics_port,
        )


def _stop_metrics_server(server: WSGIServer, thread: Thread) -> None:
    try:
        server.shutdown()
    finally:
        server.server_close()
        thread.join()


async def shutdown(ctx: dict[str, Any]) -> None:
    exporter: tuple[WSGIServer, Thread] | None = ctx.pop("metrics_server", None)
    llm = ctx.pop("llm", None)
    try:
        if exporter is not None:
            await asyncio.to_thread(_stop_metrics_server, *exporter)
        if isinstance(llm, OpenAICompatibleLLM):
            await llm.aclose()
    finally:
        await dispose_all()


class WorkerSettings:
    functions: ClassVar = [run_agent_task]
    cron_jobs: ClassVar = [cron(reconcile_tasks, second={0, 15, 30, 45})]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    job_serializer = staticmethod(serialize_job)
    job_deserializer = staticmethod(json.loads)
    job_timeout = JOB_TIMEOUT
    max_jobs = get_settings().worker_max_jobs
    keep_result = 0
    on_startup = startup
    on_shutdown = shutdown
