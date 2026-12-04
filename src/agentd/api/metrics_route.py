"""Expose API metrics and asynchronously refresh the two live gauges."""

import asyncio

from arq.constants import default_queue_name
from arq.utils import timestamp_ms
from fastapi import APIRouter, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from ..config import Settings
from ..core.logging import get_logger
from ..core.metrics import API_REGISTRY, metrics_errors_total, queue_depth, worker_active_tasks
from ..db import get_sessionmaker
from ..slot import count_all_live_slots

log = get_logger(__name__)
router = APIRouter(tags=["ops"])


async def _refresh_queue_depth(request: Request, budget: float) -> None:
    try:
        async with asyncio.timeout(budget):
            queue = request.app.state.task_queue
            now = timestamp_ms()
            async with queue.pipeline(transaction=False) as pipe:
                pipe.zcount(default_queue_name, "-inf", now)
                pipe.zcount(default_queue_name, f"({now}", "+inf")
                ready, delayed = await pipe.execute()
            ready, delayed = int(ready), int(delayed)
    except Exception as exc:
        # Isolate optional collectors, including missing app lifespan resources.
        metrics_errors_total.labels(collector="queue").inc()
        log.warning("metrics_collector_failed", collector="queue", error_type=type(exc).__name__)
        return
    queue_depth.labels(state="ready").set(ready)
    queue_depth.labels(state="delayed").set(delayed)


async def _refresh_active_slots(budget: float) -> None:
    try:
        async with asyncio.timeout(budget):
            async with get_sessionmaker()() as db:
                active = await count_all_live_slots(db)
    except Exception as exc:
        metrics_errors_total.labels(collector="db").inc()
        log.warning("metrics_collector_failed", collector="db", error_type=type(exc).__name__)
        return
    worker_active_tasks.set(active)


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    settings: Settings = request.app.state.settings
    await asyncio.gather(
        _refresh_queue_depth(request, settings.metrics_budget),
        _refresh_active_slots(settings.metrics_budget),
    )
    return Response(content=generate_latest(API_REGISTRY), media_type=CONTENT_TYPE_LATEST)
