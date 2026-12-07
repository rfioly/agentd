"""Claim queued tasks, run the agent, and persist fenced state transitions."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from time import monotonic_ns, time
from typing import Any, cast
from uuid import UUID

import structlog
from arq.connections import ArqRedis
from arq.jobs import Job, JobStatus
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ..agent.llm import LLM
from ..agent.loop import run_agent
from ..config import Settings
from ..core.constants import HEARTBEAT_INTERVAL, STALE_AFTER
from ..core.logging import get_logger
from ..core.metrics import quota_rejections_worker, task_duration, tasks_total
from ..core.trace import clear_trace_id, set_trace_id
from ..models import Event, Task, TaskStatus
from ..queue import JOB_TIMEOUT, enqueue_task, is_cancel_requested, job_id, publish_event
from ..sandbox.docker_sandbox import DockerSandbox
from ..sandbox.limits import SandboxLimits
from ..sandbox.quota import WorkspaceQuotaManager
from ..slot import acquire_execution_slot, purge_expired_slots, refresh_slot, release_slot
from ..task_state import append_event, change_status
from ..tools.base import ToolContext
from ..tools.builtin import build_default_registry, build_registry
from .local_llm import LocalLLM
from .tool_calls import TOOL_COMPLETED, PendingToolCall, append_tool_call
from .workspaces import task_workspace

log = get_logger(__name__)
RECOVERY_DELIVERY = ":recovery:"
DEFER_DELIVERY = ":defer:"
DEFER_SECONDS = 5
_TERMINAL = frozenset(
    {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMEOUT}
)


class ClaimOutcome(StrEnum):
    RUN = "run"
    SKIP = "skip"
    DEFER = "defer"


class Cancelled(Exception):
    """The task's tenant requested cancellation."""


async def recover_stale_tasks(maker: async_sessionmaker[AsyncSession]) -> list[Event]:
    cutoff = datetime.now(UTC) - STALE_AFTER
    events: list[Event] = []
    async with maker.begin() as db:
        tasks = await db.scalars(
            select(Task)
            .where(
                Task.status == TaskStatus.RUNNING,
                func.coalesce(Task.heartbeat_at, Task.started_at) < cutoff,
            )
            .with_for_update(skip_locked=True)
        )
        for task in tasks:
            events.append(
                await change_status(db, task, TaskStatus.PENDING, reason="worker_recovery")
            )
        await purge_expired_slots(db, cutoff=cutoff)
    return events


async def enqueue_pending_tasks(ctx: dict[str, Any]) -> None:
    """Reconcile durable pending rows with the queue after an interrupted submit."""
    maker: async_sessionmaker[AsyncSession] = ctx["db"]
    queue: ArqRedis = ctx["redis"]
    last_seq = (
        select(func.max(Event.seq))
        .where(Event.task_id == Task.id)
        .correlate(Task)
        .scalar_subquery()
    )
    async with maker() as db:
        pending = await db.execute(
            select(Task.id, Task.attempts, Event.seq, Event.payload)
            .outerjoin(Event, (Event.task_id == Task.id) & (Event.seq == last_seq))
            .where(Task.status == TaskStatus.PENDING)
        )
    for task_id, attempts, seq, payload in pending:
        canonical_id = job_id(task_id, attempts)
        if await queue.get(_deferred_key(canonical_id)):
            continue
        if (
            seq is not None
            and payload is not None
            and payload.get("reason") == "worker_recovery"
            and await Job(canonical_id, queue).status() == JobStatus.in_progress
        ):
            # A hard-killed worker's ARQ lease can outlive the DB heartbeat by minutes.
            await queue.enqueue_job(
                "run_agent_task", str(task_id), _job_id=f"{canonical_id}{RECOVERY_DELIVERY}{seq}"
            )
        else:
            await enqueue_task(queue, task_id, attempts)


def _deferred_key(canonical_id: str) -> str:
    return f"agentd:quota_defer:{canonical_id}"


async def _defer_task(
    maker: async_sessionmaker[AsyncSession],
    queue: ArqRedis,
    task_id: UUID,
    previous_attempt_id: str | None,
) -> None:
    async with maker() as db:
        attempts = await db.scalar(
            select(Task.attempts).where(Task.id == task_id, Task.status == TaskStatus.PENDING)
        )
    if attempts is None:
        return
    canonical_id = job_id(task_id, attempts)
    if previous_attempt_id is not None and canonical_id != previous_attempt_id:
        return

    bucket = int(time() // DEFER_SECONDS)
    delay = DEFER_SECONDS + task_id.int % 3
    try:
        await queue.enqueue_job(
            "run_agent_task",
            str(task_id),
            _job_id=f"{canonical_id}{DEFER_DELIVERY}{bucket}",
            _defer_by=timedelta(seconds=delay),
        )
        # Reconciliation should leave the already-scheduled delivery its backoff.
        await queue.set(_deferred_key(canonical_id), "1", ex=delay)
    except RedisError:
        log.warning("task_quota_redelivery_deferred", task_id=str(task_id))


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
                if current is None or task.started_at is None:
                    return
                now = datetime.now(UTC)
                slot_live = await refresh_slot(
                    db, task.id, task.attempts, started_at=task.started_at, heartbeat_at=now
                )
                if not slot_live:
                    return
                current.heartbeat_at = now
        except (SQLAlchemyError, OSError):
            log.warning("task_heartbeat_failed", task_id=str(task.id), exc_info=True)


async def _claim(
    maker: async_sessionmaker[AsyncSession], queue: ArqRedis, task_id: UUID, arq_id: str | None
) -> tuple[ClaimOutcome, Task | None]:
    async with maker.begin() as db:
        task = await db.scalar(select(Task).where(Task.id == task_id).with_for_update())
        if task is None or task.status != TaskStatus.PENDING:
            return ClaimOutcome.SKIP, None
        if arq_id is not None and arq_id != job_id(task.id, task.attempts):
            return ClaimOutcome.SKIP, None
        if await is_cancel_requested(queue, task_id):
            event = await change_status(db, task, TaskStatus.CANCELLED)
            outcome = ClaimOutcome.SKIP
        else:
            claimed_at = await acquire_execution_slot(db, task)
            if claimed_at is None:
                quota_rejections_worker.labels(reason="concurrent").inc()
                return ClaimOutcome.DEFER, None
            event = await change_status(db, task, TaskStatus.RUNNING, now=claimed_at)
            outcome = ClaimOutcome.RUN
    await publish_event(queue, event)
    return outcome, task if outcome == ClaimOutcome.RUN else None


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
        started_at = task.started_at
        if started_at is None:
            return
        await release_slot(db, task.id, task.attempts, started_at=started_at)
        if current is None:
            return
        # Serialize this final check against the API's cancel endpoint.
        if status != TaskStatus.CANCELLED and await is_cancel_requested(queue, task.id):
            status, output, error, reason = TaskStatus.CANCELLED, None, None, None
        current.output = output
        current.error = error
        event = await change_status(db, current, status, reason=reason)
        finished_at = current.finished_at
    if status in _TERMINAL:
        tasks_total.labels(status=status.value).inc()
        if finished_at is not None:
            # SQLite test sessions may load an otherwise UTC timestamp without its offset.
            started_at = (
                started_at if started_at.tzinfo is not None else started_at.replace(tzinfo=UTC)
            )
            task_duration.labels(status=status.value).observe(
                max((finished_at - started_at).total_seconds(), 0.0)
            )
    await publish_event(queue, event)


async def run_agent_task(ctx: dict[str, Any], task_id: str) -> None:
    maker: async_sessionmaker[AsyncSession] = ctx["db"]
    queue: ArqRedis = ctx["redis"]
    delivery_id: str | None = ctx.get("job_id")
    attempt_id = (
        delivery_id.split(RECOVERY_DELIVERY, 1)[0].split(DEFER_DELIVERY, 1)[0]
        if delivery_id is not None
        else None
    )
    identifier = UUID(task_id)
    outcome, task = await _claim(maker, queue, identifier, attempt_id)
    if outcome == ClaimOutcome.DEFER:
        await _defer_task(maker, queue, identifier, attempt_id)
    if task is None:
        return
    llm: LLM = ctx.get("llm") or LocalLLM()
    max_turns: int = ctx.get("llm_max_turns", 12)
    max_task_tokens: int | None = ctx.get("llm_max_task_tokens")
    sandbox: DockerSandbox | None = ctx.get("sandbox")
    manager: WorkspaceQuotaManager | None = ctx.get("workspace_manager")
    workspace_disk_mb: int = ctx.get("workspace_disk_mb", SandboxLimits().disk_mb)
    require_workspace_quota: bool = ctx.get("require_workspace_quota", False)
    pending_calls: dict[str, PendingToolCall] = {}

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        received_ns = monotonic_ns()
        cancel_requested = await is_cancel_requested(queue, task.id)
        if cancel_requested and event_type not in TOOL_COMPLETED:
            raise Cancelled
        async with maker.begin() as db:
            current = await _own_run(db, task)
            if current is None:
                raise Cancelled
            if event_type in TOOL_COMPLETED:
                call = pending_calls.pop(cast(str, payload["id"]), None)
                if call is not None:
                    payload = {**payload, "call_seq": call.event_seq}
                    await append_tool_call(db, current, call, payload, received_ns)
            event = await append_event(db, current, event_type, payload)
            if event_type == "tool_call":
                pending_calls[cast(str, payload["id"])] = PendingToolCall(
                    name=cast(str, payload["name"]),
                    args=cast(dict[str, Any], payload["args"]),
                    event_seq=event.seq,
                    started_ns=received_ns,
                )
        await publish_event(queue, event)
        if cancel_requested:
            raise Cancelled

    set_trace_id(task.trace_id)
    heartbeat = asyncio.create_task(_heartbeat(maker, task), name=f"heartbeat:{task_id}")
    try:
        with structlog.contextvars.bound_contextvars(trace_id=task.trace_id, task_id=task_id):
            try:
                # Leave time to persist timeout state before ARQ's hard deadline.
                async with asyncio.timeout(JOB_TIMEOUT - 1):
                    async with task_workspace(
                        task.id,
                        task.started_at,
                        manager,
                        required=require_workspace_quota,
                        sandbox=sandbox,
                    ) as workspace:
                        worker_settings = cast(Settings | None, ctx.get("settings"))
                        tools = (
                            build_registry(worker_settings, sandbox)
                            if worker_settings is not None
                            else build_default_registry(sandbox)
                        )
                        tool_ctx = ToolContext(
                            task_id,
                            task.trace_id,
                            workspace.root,
                            {"workspace_quota": workspace, "workspace_disk_mb": workspace_disk_mb},
                        )
                        output = await run_agent(
                            task.input,
                            tools,
                            llm,
                            tool_ctx,
                            max_turns=max_turns,
                            max_total_tokens=max_task_tokens,
                            emit=emit,
                        )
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
