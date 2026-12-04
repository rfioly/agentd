"""FastAPI app 工厂。

用工厂而不是模块级 app 变量：测试要能起多个独立实例，且要能注入不同配置。
模块级单例在测试里只能靠 monkeypatch 全局，跑完还会互相污染。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint

from . import __version__
from .api import metrics_route, ops, stream, tasks
from .config import Settings, get_settings
from .core.logging import configure_logging, get_logger
from .core.metrics import http_request_duration, http_requests_total, slow_queries_api
from .core.slow_query import install_slow_query_logging
from .core.trace import clear_trace_id, ensure_trace_id, set_trace_id
from .db import dispose_all, init_engine, init_redis
from .queue import create_task_queue

log = get_logger(__name__)
_TRACE_ID = re.compile(r"[0-9a-fA-F]{32}")
_HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"}
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时建连接，退出时关干净。

    这里不主动 ping：DB 没起来时进程仍应能启动，由 /readyz 报 503。
    启动即失败的进程在容器编排里会陷入 CrashLoopBackOff，日志还看不到
    真正的错误原因。
    """
    settings: Settings = app.state.settings
    configure_logging(settings.log_level, json_output=True)

    engine = init_engine(settings)
    install_slow_query_logging(engine, slow_queries_api, settings.slow_query_ms)
    init_redis(settings)
    queue = create_task_queue(settings)
    app.state.task_queue = queue

    if settings.is_dev_salt:
        log.warning("api_key_salt_is_default", hint="线上必须覆盖 API_KEY_SALT")

    log.info("app_started", port=settings.api_port)
    try:
        yield
    finally:
        try:
            await queue.aclose(close_connection_pool=True)
        finally:
            await dispose_all()
        log.info("app_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    app = FastAPI(
        title="agentd",
        version=__version__,
        description="多租户 Agent 执行平台",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    @app.middleware("http")
    async def metrics_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = perf_counter()
        response = await call_next(request)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        method = request.method if request.method in _HTTP_METHODS else "OTHER"
        elapsed = perf_counter() - started
        http_requests_total.labels(
            method=method, route=route, status=str(response.status_code)
        ).inc()
        http_request_duration.labels(method=method, route=route).observe(elapsed)
        return response

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next: RequestResponseEndpoint) -> Response:
        """给每个请求绑定 trace_id，回写进响应头。"""
        incoming = request.headers.get("X-Trace-Id")
        if incoming and _TRACE_ID.fullmatch(incoming):
            set_trace_id(incoming)
        trace_id = ensure_trace_id()
        request.state.trace_id = trace_id

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled_error", path=request.url.path)
            response = JSONResponse(
                status_code=500,
                content={"detail": "internal error", "trace_id": trace_id},
            )
        finally:
            clear_trace_id()
            structlog.contextvars.clear_contextvars()

        response.headers["X-Trace-Id"] = trace_id
        return response

    app.include_router(ops.router)
    app.include_router(metrics_route.router)
    app.include_router(tasks.router)
    app.include_router(stream.router)

    # CORS 必须在所有 @app.middleware 之后 add_middleware：Starlette 把它插在
    # 栈顶（最后注册的最先执行），这样预检请求不会进 trace/metrics 中间件。
    # 如果先 add_middleware，OPTIONS 预检会在 trace_middleware 里被 call_next
    # 一路传到底，路由不存在就返回 405，浏览器直接判定 CORS 失败。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_credentials=False,
        # Authorization 必须显式列出：CORS 默认不把自定义鉴权头当简单头，
        # 不写的话浏览器预检直接拒，前端看到的是「CORS 失败」而不是 401，
        # 排查方向会被带偏到反代上。
        allow_headers=["Authorization", "Content-Type", "X-Trace-Id", "Last-Event-ID"],
        allow_methods=["GET", "POST", "OPTIONS"],
        expose_headers=["X-Trace-Id"],
        max_age=600,
    )
    return app


app = create_app()
