"""Export finished agentd tasks to trace2eval JSONL."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from uuid import UUID

from agentd.config import get_settings
from agentd.db import dispose_all, get_sessionmaker, init_engine
from agentd.export_trace2eval import DEFAULT_EXPORT_STATUSES, export_tasks_to_jsonl
from agentd.models import TaskStatus


def _parse_statuses(raw: str | None) -> tuple[TaskStatus, ...]:
    if not raw:
        return DEFAULT_EXPORT_STATUSES
    return tuple(TaskStatus(item.strip()) for item in raw.split(",") if item.strip())


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    init_engine(settings)
    try:
        maker = get_sessionmaker()
        tenant_id = UUID(args.tenant_id) if args.tenant_id else None
        statuses = _parse_statuses(args.statuses)
        return await export_tasks_to_jsonl(
            maker,
            Path(args.output),
            tenant_id=tenant_id,
            statuses=statuses,
            limit=args.limit,
        )
    finally:
        await dispose_all()


def main() -> None:
    parser = argparse.ArgumentParser(description="Export agentd tasks as trace2eval JSONL.")
    parser.add_argument("-o", "--output", default="traces.jsonl", help="Output JSONL file path")
    parser.add_argument("--tenant-id", default=None, help="Filter by tenant UUID")
    parser.add_argument(
        "--statuses",
        default=None,
        help="Comma-separated task statuses (default: succeeded,failed,timeout)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of tasks to export")
    args = parser.parse_args()

    count = asyncio.run(_run(args))
    print(f"exported {count} task(s) -> {args.output}")
    if count > 0:
        print(f"next: trace2eval build {args.output} -o evalset/")


if __name__ == "__main__":
    main()
