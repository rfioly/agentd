"""把 agentd 的任务与事件记录导出为 trace2eval 标准 JSONL。

trace2eval（https://github.com/rfioly/trace2eval）从线上调用日志构建回归评测集。
这里只读取已有 tasks / events 表，不改表结构，按 (created_at, id) 确定性排序输出。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import Event, Task, TaskStatus

DEFAULT_EXPORT_STATUSES: tuple[TaskStatus, ...] = (
    TaskStatus.SUCCEEDED,
    TaskStatus.FAILED,
    TaskStatus.TIMEOUT,
)
_NEGATIVE_STATUSES = frozenset({TaskStatus.FAILED, TaskStatus.TIMEOUT})


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _latency_ms(task: Task) -> float | None:
    if task.started_at is None or task.finished_at is None:
        return None
    delta = (_as_utc(task.finished_at) - _as_utc(task.started_at)).total_seconds()
    return round(max(delta, 0.0) * 1000.0, 2)


def _summarize_events(events: Sequence[Event]) -> dict[str, Any]:
    tool_calls = 0
    tool_errors = 0
    prompt_tokens = 0
    completion_tokens = 0
    has_tokens = False

    for event in events:
        if event.type == "tool_call":
            tool_calls += 1
        elif event.type == "tool_error":
            tool_errors += 1
        elif event.type == "tool_result" and event.payload.get("ok") is False:
            tool_errors += 1
        elif event.type == "turn_end":
            usage = event.payload.get("usage")
            if isinstance(usage, dict):
                p = usage.get("prompt_tokens")
                c = usage.get("completion_tokens")
                if isinstance(p, int) and not isinstance(p, bool):
                    prompt_tokens += max(p, 0)
                    has_tokens = True
                if isinstance(c, int) and not isinstance(c, bool):
                    completion_tokens += max(c, 0)
                    has_tokens = True

    summary: dict[str, Any] = {
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
    }
    if has_tokens:
        summary["tokens"] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
    return summary


def task_to_trace_record(task: Task, events: Sequence[Event] = ()) -> dict[str, Any]:
    """把单条 Task（及其事件流）转换成 trace2eval 兼容的 JSONL 对象。"""
    record: dict[str, Any] = {
        "id": str(task.id),
        "trace_id": task.trace_id,
        "input": task.input,
        "output": task.output or "",
        "status": task.status.value,
        "attempts": task.attempts,
        "retried": task.attempts > 1,
    }
    latency = _latency_ms(task)
    if latency is not None:
        record["latency_ms"] = latency
    if task.status in _NEGATIVE_STATUSES:
        record["feedback"] = "negative"
    if task.error:
        record["error"] = task.error

    summary = _summarize_events(events)
    record["tool_calls"] = summary["tool_calls"]
    record["tool_errors"] = summary["tool_errors"]
    if "tokens" in summary:
        record["tokens"] = summary["tokens"]
    return record


async def export_tasks_to_jsonl(
    maker: async_sessionmaker[AsyncSession],
    output_path: Path,
    *,
    tenant_id: UUID | None = None,
    statuses: Sequence[TaskStatus] = DEFAULT_EXPORT_STATUSES,
    limit: int | None = None,
) -> int:
    """从数据库读取终态任务并确定性写出 trace2eval JSONL，返回导出条数。"""
    stmt = (
        select(Task)
        .where(Task.status.in_(list(statuses)))
        .order_by(Task.created_at.asc(), Task.id.asc())
    )
    if tenant_id is not None:
        stmt = stmt.where(Task.tenant_id == tenant_id)
    if limit is not None:
        stmt = stmt.limit(limit)

    async with maker() as db:
        tasks = list(await db.scalars(stmt))
        events_by_task: dict[UUID, list[Event]] = {}
        if tasks:
            task_ids = [t.id for t in tasks]
            rows = await db.scalars(
                select(Event)
                .where(Event.task_id.in_(task_ids))
                .order_by(Event.task_id.asc(), Event.seq.asc())
            )
            for ev in rows:
                events_by_task.setdefault(ev.task_id, []).append(ev)

    lines = [
        json.dumps(
            task_to_trace_record(task, events_by_task.get(task.id, ())),
            ensure_ascii=False,
            sort_keys=True,
        )
        for task in tasks
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    await asyncio.to_thread(_write_jsonl, output_path, payload)
    return len(lines)


def _write_jsonl(output_path: Path, payload: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(payload, encoding="utf-8", newline="\n")
