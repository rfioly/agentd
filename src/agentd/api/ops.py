"""运维端点：/healthz 与 /readyz。

两者区别是刻意的：
- /healthz 只回答「进程还活着吗」。不碰任何外部依赖，所以它永远快。
  K8s 的 livenessProbe 用它——数据库挂了不该重启进程，重启也没用。
- /readyz 回答「现在能接流量吗」。真 ping DB 和 Redis。
  K8s 的 readinessProbe 用它——依赖没起来就把这个 Pod 摘出负载均衡。

把 liveness 写成会查数据库的，是线上最经典的自杀式配置：数据库抖动一下，
所有 Pod 一起被重启，雪崩。
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request, Response, status

from ..config import get_settings
from ..db import probe_db, probe_redis

router = APIRouter(tags=["ops"])


@router.get("/healthz", summary="存活检查")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", summary="就绪检查")
async def readyz(request: Request, response: Response) -> dict[str, object]:
    settings = get_settings()
    timeout = settings.readyz_timeout

    # 并行探测，别串行等两个超时
    db_res, redis_res = await asyncio.gather(
        probe_db(timeout),
        probe_redis(timeout),
    )
    db_ok, db_detail = db_res
    redis_ok, redis_detail = redis_res

    checks = {
        "database": {"ok": db_ok, "detail": db_detail},
        "redis": {"ok": redis_ok, "detail": redis_detail},
    }
    all_ok = db_ok and redis_ok

    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    payload: dict[str, object] = {
        "status": "ok" if all_ok else "degraded",
        "checks": checks,
    }
    trace_id = getattr(request.state, "trace_id", None)
    if trace_id:
        payload["trace_id"] = trace_id
    return payload
