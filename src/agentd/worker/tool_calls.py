"""Persist completed tool calls under the same lock as their events."""

from dataclasses import dataclass
from math import ceil
from typing import Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Task, ToolCall

TOOL_COMPLETED = frozenset({"tool_result", "tool_error"})


@dataclass(frozen=True, slots=True)
class PendingToolCall:
    name: str
    args: dict[str, Any]
    event_seq: int
    started_ns: int


async def append_tool_call(
    db: AsyncSession,
    task: Task,
    call: PendingToolCall,
    payload: dict[str, Any],
    finished_ns: int,
) -> None:
    latest = await db.scalar(select(func.max(ToolCall.seq)).where(ToolCall.task_id == task.id))
    reason: object = payload.get("reason")
    result: object = payload.get("result")
    if isinstance(result, dict) and result.get("timed_out") is True and payload.get("ok") is False:
        status = "timeout"
    elif reason in ("timeout", "unknown_tool", "bad_args"):
        status = str(reason)
    else:
        status = "ok" if payload.get("ok") else "error"
    db.add(
        ToolCall(
            task_id=task.id,
            seq=(latest or 0) + 1,
            tool_name=call.name,
            args=call.args,
            result=result,
            status=status,
            error=cast(str | None, payload.get("error")),
            duration_ms=ceil((finished_ns - call.started_ns) / 1_000_000),
        )
    )
