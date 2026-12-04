"""FastAPI app 工厂。

用工厂而不是模块级 app 变量：测试要能起多个独立实例，且要能注入不同配置。
模块级单例在测试里只能靠 monkeypatch 全局，跑完还会互相污染。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import ops, tasks
from .config import Settings, get_settings
from .core.logging import configure_logging, get_logger
from .core.trace import clear_trace_id, ensure_trace_id, set_trace_id
from .db import dispose_all, init_engine, init_redis
from .queue import create_task_queue

log = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时建连接，退出时关干净。

    这里不主动 ping：DB 没起来时进程仍应能启动，由 /readyz 报 503。
    启动即失败的进程在容器编排里会陷入 CrashLoopBackOff，日志还看不到
    真正的错误原因。
    """
    settings: Settings = app.state.settings
    configure_logging(settings.log_level, json_output=True)

    init_engine(settings)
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
        version="0.1.0",
        description="多租户 Agent 执行平台",
        lifespan=lifespan,
    )
    app.state.settings = cfg

    @app.middleware("http")
    async def trace_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        """给每个请求绑定 trace_id，回写进响应头。"""
        incoming = request.headers.get("X-Trace-Id")
        if incoming:
            set_trace_id(incoming)
        trace_id = ensure_trace_id()
        request.state.trace_id = trace_id

        # 让 structlog 的每条日志自动带上 trace_id
        import structlog

        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(trace_id=trace_id)

        try:
            response = await call_next(request)
        except Exception:
            log.exception("unhandled_error", path=request.url.path)
            return JSONResponse(
                status_code=500,
                content={"detail": "internal error", "trace_id": trace_id},
            )
        finally:
            clear_trace_id()
            structlog.contextvars.clear_contextvars()

        response.headers["X-Trace-Id"] = trace_id
        return response

    app.include_router(ops.router)
    app.include_router(tasks.router)
    return app


app = create_app()
