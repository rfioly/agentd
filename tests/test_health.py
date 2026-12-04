"""健康检查的契约测试。

测的不是「服务能跑」，是三条明确的行为承诺：
1. /healthz 永远 200 且不碰外部依赖
2. /readyz 依赖全通时 200，任一挂掉时 503 并指出是谁
3. 每个响应都带 X-Trace-Id
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agentd import db


async def test_healthz_returns_ok(client: AsyncClient) -> None:
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_healthz_does_not_touch_dependencies(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """把两个 probe 换成会炸的函数，/healthz 仍必须 200。

    这条是 liveness probe 的安全底线：数据库挂了不该重启进程。
    """

    async def boom(*args: object, **kwargs: object) -> tuple[bool, str]:
        raise AssertionError("/healthz 不应该调用任何依赖探测")

    monkeypatch.setattr(db, "probe_db", boom)
    monkeypatch.setattr(db, "probe_redis", boom)

    resp = await client.get("/healthz")
    assert resp.status_code == 200


async def test_readyz_all_ok(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def ok(*args: object, **kwargs: object) -> tuple[bool, str]:
        return True, "ok"

    monkeypatch.setattr("agentd.api.ops.probe_db", ok)
    monkeypatch.setattr("agentd.api.ops.probe_redis", ok)

    resp = await client.get("/readyz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["checks"]["database"]["ok"] is True
    assert body["checks"]["redis"]["ok"] is True


async def test_readyz_db_down_returns_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def db_fail(*args: object, **kwargs: object) -> tuple[bool, str]:
        return False, "connection refused"

    async def redis_ok(*args: object, **kwargs: object) -> tuple[bool, str]:
        return True, "ok"

    monkeypatch.setattr("agentd.api.ops.probe_db", db_fail)
    monkeypatch.setattr("agentd.api.ops.probe_redis", redis_ok)

    resp = await client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["checks"]["database"] == {"ok": False, "detail": "connection refused"}
    assert body["checks"]["redis"]["ok"] is True


async def test_readyz_both_down_names_both(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(*args: object, **kwargs: object) -> tuple[bool, str]:
        return False, "down"

    monkeypatch.setattr("agentd.api.ops.probe_db", fail)
    monkeypatch.setattr("agentd.api.ops.probe_redis", fail)

    resp = await client.get("/readyz")
    assert resp.status_code == 503
    body = resp.json()
    assert body["checks"]["database"]["ok"] is False
    assert body["checks"]["redis"]["ok"] is False


async def test_every_response_has_trace_id(client: AsyncClient) -> None:
    resp = await client.get("/healthz")
    trace_id = resp.headers.get("X-Trace-Id")
    assert trace_id is not None
    assert len(trace_id) == 32
    int(trace_id, 16)  # 必须是合法 hex


async def test_incoming_trace_id_is_reused(client: AsyncClient) -> None:
    """上游传了 trace_id 就复用，别自己另起一个——否则链路断了。"""
    fixed = "a" * 32
    resp = await client.get("/healthz", headers={"X-Trace-Id": fixed})
    assert resp.headers["X-Trace-Id"] == fixed
