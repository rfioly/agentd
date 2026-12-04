"""Claim queued tasks, run the agent, and persist fenced state transitions."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID

import structlog
from arq.connections import ArqRedis
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..agent.llm import LLM
from ..agent.loop import run_agent
from ..core.logging import get_logger
from ..core.trace import clear_trace_id, set_trace_id
from ..models import Task, TaskStatus
from ..queue import JOB_TIMEOUT, cancel_key, enqueue_task, job_id
from ..task_state import append_event, change_status
from ..tools.base import ToolContext
from ..tools.builtin import build_default_registry
from .local_llm import LocalLLM

log = get_logger(__name__)
HEARTBEAT_INTERVAL = 10


class Cancelled(Exception):
    """The task's tenant requested cancellation."""


async def recover_stale_tasks(maker: async_sessionmaker[AsyncSession]) -> None:
    cutoff = datetime.now(UTC) - timedelta(minutes=10)
    async with maker.begin() as db:
        tasks = await db.scalars(
            select(Task)
            .where(Task.status == TaskStatus.RUNNING, Task.started_at < cutoff)
            .with_for_update(skip_locked=True)
        )
        for task in tasks:
            await change_status(db, task, TaskStatus.PENDING, reason="worker_recovery")


async def enqueue_pending_tasks(ctx: dict[str, Any]) -> None:
    """Reconcile durable pending rows with the queue after an interrupted submit."""
    maker: async_sessionmaker[AsyncSession] = ctx["db"]
    queue: ArqRedis = ctx["redis"]
    async with maker() as db:
        pending = await db.execute(
            select(Task.id, Task.attempts).where(Task.status == TaskStatus.PENDING)
        )
    for task_id, attempts in pending:
        await enqueue_task(queue, task_id, attempts)


async def _own_run(db: AsyncSession, task: Task) -> Task | None:
    # Both the API retry and stale-worker recovery can supersede a running job.
    return await db.scalar(
        select(Task)
        .where(
            Task.id == task.id,
            Task.status == TaskStatus.RUNNING,
            Task.attempts == task.attempts,
            Task.started_at == task.started_at,
        )
        .with_for_update()
    )


async def _heartbeat(maker: async_sessionmaker[AsyncSession], task: Task) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        try:
            async with maker.begin() as db:
                current = await _own_run(db, task)
                if current is None:
                    return
                current.heartbeat_at = datetime.now(UTC)
        except (SQLAlchemyError, OSError):
            log.warning("task_heartbeat_failed", task_id=str(task.id), exc_info=True)


async def _claim(
    maker: async_sessionmaker[AsyncSession], queue: ArqRedis, task_id: UUID, arq_id: str | None
) -> Task | None:
    async with maker.begin() as db:
        task = await db.scalar(select(Task).where(Task.id == task_id).with_for_update())
        if task is None or task.status != TaskStatus.PENDING:
            return None
        if arq_id is not None and arq_id != job_id(task.id, task.attempts):
            return None
        if await queue.get(cancel_key(task_id)):
            await change_status(db, task, TaskStatus.CANCELLED)
            return None
        await change_status(db, task, TaskStatus.RUNNING)
    return task


async def _finish(
    maker: async_sessionmaker[AsyncSession],
    queue: ArqRedis,
    task: Task,
    status: TaskStatus,
    *,
    output: str | None = None,
    error: str | None = None,
    reason: str | None = None,
) -> None:
    async with maker.begin() as db:
        current = await _own_run(db, task)
        if current is None:
            return
        # Serialize this final check against the API's cancel endpoint.
        if status != TaskStatus.CANCELLED and await queue.get(cancel_key(task.id)):
            status, output, error, reason = TaskStatus.CANCELLED, None, None, None
        current.output = output
        current.error = error
        await change_status(db, current, status, reason=reason)


async def run_agent_task(ctx: dict[str, Any], task_id: str) -> None:
    maker: async_sessionmaker[AsyncSession] = ctx["db"]
    queue: ArqRedis = ctx["redis"]
    task = await _claim(maker, queue, UUID(task_id), ctx.get("job_id"))
    if task is None:
        return
    llm: LLM = ctx.get("llm") or LocalLLM()

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        if await queue.get(cancel_key(task.id)):
            raise Cancelled
        async with maker.begin() as db:
            current = await _own_run(db, task)
            if current is None:
                raise Cancelled
            await append_event(db, current, event_type, payload)

    set_trace_id(task.trace_id)
    heartbeat = asyncio.create_task(_heartbeat(maker, task), name=f"heartbeat:{task_id}")
    try:
        with structlog.contextvars.bound_contextvars(trace_id=task.trace_id, task_id=task_id):
            try:
                # Leave time to persist timeout state before ARQ's hard deadline.
                async with asyncio.timeout(JOB_TIMEOUT - 1):
                    with TemporaryDirectory(prefix="agentd-") as tmp:
                        tools = build_default_registry()
                        tool_ctx = ToolContext(task_id, task.trace_id, Path(tmp))
                        output = await run_agent(task.input, tools, llm, tool_ctx, emit=emit)
            except Cancelled:
                await _finish(maker, queue, task, TaskStatus.CANCELLED)
            except TimeoutError:
                await _finish(maker, queue, task, TaskStatus.TIMEOUT, error="Task timed out")
            except asyncio.CancelledError:
                await _finish(maker, queue, task, TaskStatus.PENDING, reason="worker_interrupted")
                raise
            except Exception as exc:
                log.exception("agent_task_failed")
                await _finish(maker, queue, task, TaskStatus.FAILED, error=str(exc))
            else:
                await _finish(maker, queue, task, TaskStatus.SUCCEEDED, output=output)
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
        clear_trace_id()
