"""HttpGetTool 的 SSRF 防护、逐跳重定向校验与流式内存上限测试。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from agentd.tools.base import ToolContext
from agentd.tools.http_get import HttpGetTool


async def _public_resolver(host: str, port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/metrics",
        "http://127.0.0.2:8000/metrics",
        "http://localhost./healthz",
        "http://sub.localhost/secret",
        "http://10.0.0.1/internal",
        "http://172.17.0.1:5432/",
        "http://192.168.1.10/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://[::ffff:127.0.0.1]:8000/metrics",
        "http://[::1]:8000/",
        "file:///etc/passwd",
    ],
)
async def test_http_get_blocks_private_and_non_public_targets(tmp_path: Path, url: str) -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="should never reach")

    tool = HttpGetTool(resolver=_public_resolver, transport=httpx.MockTransport(handler))
    result = await tool.run({"url": url}, ToolContext("t1", "tr1", tmp_path))
    assert not result.ok
    assert not called


async def test_http_get_blocks_dns_resolving_to_private_ip(tmp_path: Path) -> None:
    called = False

    async def evil_resolver(host: str, port: int) -> list[str]:
        return ["93.184.216.34", "172.17.0.2"]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="leak")

    tool = HttpGetTool(resolver=evil_resolver, transport=httpx.MockTransport(handler))
    result = await tool.run(
        {"url": "https://rebind.example/data"}, ToolContext("t1", "tr1", tmp_path)
    )
    assert not result.ok
    assert "非公网" in (result.error or "")
    assert not called


async def test_http_get_blocks_redirect_ssrf(tmp_path: Path) -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8000/metrics"})

    tool = HttpGetTool(resolver=_public_resolver, transport=httpx.MockTransport(handler))
    result = await tool.run(
        {"url": "https://public.example/go"}, ToolContext("t1", "tr1", tmp_path)
    )
    assert not result.ok
    assert seen_urls == ["https://public.example/go"]


async def test_http_get_follows_public_redirect_and_caps_hops(tmp_path: Path) -> None:
    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "/final"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="hello public")

    tool = HttpGetTool(resolver=_public_resolver, transport=httpx.MockTransport(ok_handler))
    ok = await tool.run({"url": "https://public.example/start"}, ToolContext("t1", "tr1", tmp_path))
    assert ok.ok
    assert ok.data == {
        "status_code": 200,
        "content_type": "text/plain",
        "body": "hello public",
    }

    def loop_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://public.example/loop"})

    loop_tool = HttpGetTool(
        resolver=_public_resolver,
        transport=httpx.MockTransport(loop_handler),
        max_redirects=2,
    )
    too_many = await loop_tool.run(
        {"url": "https://public.example/loop"}, ToolContext("t1", "tr1", tmp_path)
    )
    assert not too_many.ok
    assert "重定向次数超过上限" in (too_many.error or "")


async def test_http_get_streams_and_stops_at_byte_limit(tmp_path: Path) -> None:
    chunks_yielded = 0

    class HugeStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal chunks_yielded
            for _ in range(100):
                chunks_yielded += 1
                yield b"A" * 1024

        async def aclose(self) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=HugeStream())

    tool = HttpGetTool(
        resolver=_public_resolver,
        transport=httpx.MockTransport(handler),
        max_body_bytes=4096,
    )
    result = await tool.run(
        {"url": "https://public.example/huge"}, ToolContext("t1", "tr1", tmp_path)
    )
    assert result.ok
    assert isinstance(result.data, dict)
    assert "已截断" in result.data["body"]
    assert chunks_yielded <= 6
