"""DB / Redis 连接的创建与探测。

两个 probe 函数返回 (ok, detail) 而不是抛异常：/readyz 需要把「哪个依赖挂了」
写进响应体，让运维一眼看出该修什么。抛异常的话上层只能拿到一个 traceback。
"""

from __future__ import annotations

import asyncio
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import Settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None
_redis: aioredis.Redis | None = None


def init_engine(settings: Settings) -> AsyncEngine:
    """建 engine 并缓存。重复调用返回同一个实例。"""
    global _engine, _sessionmaker
    if _engine is None:
        _engine = create_async_engine(
            settings.database_url,
            echo=False,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
        )
        _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        raise RuntimeError("engine 尚未初始化，请先调用 init_engine()")
    return _sessionmaker


def init_redis(settings: Settings) -> aioredis.Redis:
    global _redis
    if _redis is None:
        # redis-py 5.x 的 from_url 没有类型标注，这里显式标注返回值
        _redis = aioredis.from_url(  # type: ignore[no-untyped-call]
            settings.redis_url,
            encoding="utf-8",
            decode_responses=False,
        )
    return _redis


def get_redis() -> aioredis.Redis:
    if _redis is None:
        raise RuntimeError("redis 尚未初始化，请先调用 init_redis()")
    return _redis


async def probe_db(budget: float = 2.0) -> tuple[bool, str]:
    """ping 一次数据库。返回 (ok, 说明)。

    参数叫 budget 不叫 timeout：ruff 的 ASYNC109 会把名为 timeout 的参数
    当成「应该改用 asyncio.timeout」的信号，而这里 timeout 本身就是预算值。
    """
    if _engine is None:
        return False, "engine 未初始化"
    try:
        async with asyncio.timeout(budget):
            async with _engine.connect() as conn:
                await conn.exec_driver_sql("SELECT 1")
        return True, "ok"
    except TimeoutError:
        return False, f"超时 {budget}s"
    except Exception as exc:  # 探测函数要把任何失败都转成字符串，不能抛
        return False, f"{type(exc).__name__}: {exc}"


async def probe_redis(budget: float = 2.0) -> tuple[bool, str]:
    """ping 一次 Redis。返回 (ok, 说明)。"""
    if _redis is None:
        return False, "redis 未初始化"
    try:
        async with asyncio.timeout(budget):
            pong: Any = await _redis.ping()
        return (True, "ok") if pong else (False, "ping 返回假值")
    except TimeoutError:
        return False, f"超时 {budget}s"
    except Exception as exc:  # 探测函数要把任何失败都转成字符串，不能抛
        return False, f"{type(exc).__name__}: {exc}"


async def dispose_all() -> None:
    """关掉所有连接。测试和优雅退出时用。"""
    global _engine, _sessionmaker, _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
    if _engine is not None:
        await _engine.dispose()
        _engine = None
    _sessionmaker = None
