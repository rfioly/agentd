"""测试共享 fixture。

关键取舍：**不连真数据库**。健康检查测试只验证 /healthz 的行为，它按设计
不碰任何外部依赖。真去连 Postgres 会让测试依赖 docker compose 已经起来，
CI 上多一个必须先跑的前置步骤，而且会慢 2-3 秒。

/readyz 的测试用 monkeypatch 替换 probe_db / probe_redis，验证的是
「依赖挂掉时返回 503」这个契约，不是「Postgres 真的能连上」。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from agentd.config import Settings, get_settings
from agentd.main import create_app


@pytest.fixture
def settings() -> Settings:
    """测试用配置：指向不存在的端口，确保测试不会意外连上真服务。"""
    return Settings(
        database_url="postgresql+asyncpg://test:test@127.0.0.1:5999/test",
        redis_url="redis://127.0.0.1:5998/0",
        log_level="WARNING",
        api_key_salt="test-salt",
        readyz_timeout=0.3,
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[AsyncClient]:
    """带 lifespan 的 ASGI 客户端。

    ASGITransport 默认不触发 lifespan，所以这里手动跑一遍：初始化 engine
    和 redis 客户端（不建立连接），退出时清理。
    """
    get_settings.cache_clear()
    app = create_app(settings)
    transport = ASGITransport(app=app)

    # 手动进入 lifespan
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            yield ac

    get_settings.cache_clear()
