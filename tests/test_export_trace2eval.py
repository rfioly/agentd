"""agentd 任务日志导出为 trace2eval JSONL 的单元测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.export_trace2eval import export_tasks_to_jsonl, task_to_trace_record
from agentd.models import Base, Event, Task, TaskStatus, Tenant


def test_task_to_trace_record_maps_signals_and_tokens() -> None:
    started = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
    finished = started + timedelta(milliseconds=1520)
    task_id = uuid4()
    tenant_id = uuid4()
    task = Task(
        id=task_id,
        tenant_id=tenant_id,
        status=TaskStatus.FAILED,
        input="分析昨天日志里的 500 错误",
        output="",
        error="MaxTurnsExceeded",
        attempts=2,
        trace_id="abc123",
        created_at=started,
        started_at=started,
        finished_at=finished,
    )
    events = [
        Event(task_id=task_id, seq=1, type="tool_call", payload={"name": "shell"}),
        Event(task_id=task_id, seq=2, type="tool_error", payload={"reason": "timeout"}),
        Event(
            task_id=task_id,
            seq=3,
            type="turn_end",
            payload={"usage": {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240}},
        ),
    ]

    row = task_to_trace_record(task, events)
    assert row["id"] == str(task_id)
    assert row["input"] == "分析昨天日志里的 500 错误"
    assert row["output"] == ""
    assert row["latency_ms"] == 1520.0
    assert row["feedback"] == "negative"
    assert row["retried"] is True
    assert row["tool_calls"] == 1
    assert row["tool_errors"] == 1
    assert row["tokens"] == {"prompt_tokens": 200, "completion_tokens": 40, "total_tokens": 240}


async def test_export_tasks_to_jsonl_filters_and_is_deterministic(tmp_path: Path) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker: async_sessionmaker[AsyncSession] = async_sessionmaker(engine, expire_on_commit=False)

    t0 = datetime(2026, 12, 7, 8, 0, 0, tzinfo=UTC)
    async with maker.begin() as db:
        tenant_a = Tenant(name="tenant-a")
        tenant_b = Tenant(name="tenant-b")
        db.add_all([tenant_a, tenant_b])
        await db.flush()

        task_ok = Task(
            tenant_id=tenant_a.id,
            status=TaskStatus.SUCCEEDED,
            input="列出当前目录的文件",
            output="README.md",
            attempts=1,
            trace_id="tr-ok",
            created_at=t0,
            started_at=t0,
            finished_at=t0 + timedelta(seconds=1),
        )
        task_fail = Task(
            tenant_id=tenant_a.id,
            status=TaskStatus.TIMEOUT,
            input="执行一个死循环脚本",
            output=None,
            error="Task timed out",
            attempts=2,
            trace_id="tr-timeout",
            created_at=t0 + timedelta(seconds=5),
            started_at=t0 + timedelta(seconds=5),
            finished_at=t0 + timedelta(seconds=35),
        )
        task_running = Task(
            tenant_id=tenant_a.id,
            status=TaskStatus.RUNNING,
            input="进行中的任务不应被导出",
            attempts=1,
            trace_id="tr-run",
            created_at=t0 + timedelta(seconds=10),
        )
        task_other = Task(
            tenant_id=tenant_b.id,
            status=TaskStatus.SUCCEEDED,
            input="其他租户的任务",
            output="done",
            attempts=1,
            trace_id="tr-other",
            created_at=t0 + timedelta(seconds=12),
        )
        db.add_all([task_ok, task_fail, task_running, task_other])

    out1 = tmp_path / "run1.jsonl"
    out2 = tmp_path / "run2.jsonl"
    try:
        n1 = await export_tasks_to_jsonl(maker, out1, tenant_id=tenant_a.id)
        n2 = await export_tasks_to_jsonl(maker, out2, tenant_id=tenant_a.id)
    finally:
        await engine.dispose()

    assert n1 == n2 == 2
    assert out1.read_bytes() == out2.read_bytes()

    rows = [json.loads(line) for line in out1.read_text(encoding="utf-8").splitlines()]
    assert [r["trace_id"] for r in rows] == ["tr-ok", "tr-timeout"]
    assert "feedback" not in rows[0]
    assert rows[1]["feedback"] == "negative"
    assert rows[1]["retried"] is True
    assert rows[1]["output"] == ""
