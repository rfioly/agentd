"""HTTP GET 工具。

在宿主机 worker 进程上提供最窄的只读 HTTP 抓取能力，带三道硬防线：
1. DNS 解析 + ipaddress 全网段校验，拒绝回环、私网、链路本地、CGNAT、IPv4 映射 IPv6
2. 禁用自动跳转，最多 3 跳且每一跳重新校验目标 URL（阻断 302 跳转 SSRF）
3. 流式读取并按字节上限（128 KiB）即刻截断关闭，防止超大响应把宿主机 worker 打爆内存
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, ClassVar

import httpx

from .base import ToolContext, ToolResult

MAX_BODY_BYTES = 128 * 1024
MAX_BODY = MAX_BODY_BYTES
"""响应体最大读取字节数。"""

MAX_REDIRECTS = 3
"""允许的最大重定向跳数。"""

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")

BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "169.254.169.254",  # 云元数据，SSRF 的经典靶子
        "metadata.google.internal",
        "metadata.goog",
    }
)

ResolverFn = Callable[[str, int], Awaitable[Sequence[str]]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


async def _default_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            addr = sockaddr[0]
            if isinstance(addr, str):
                ips.append(addr)
    return ips


def _is_disallowed_ip(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return True
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _parse_ip_literal(host: str) -> IPAddress | None:
    candidate = host.strip("[]")
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


async def _validate_target_url(url: str, resolver: ResolverFn) -> str | None:
    """校验 URL 协议、主机名及解析后的全部 IP。返回错误文案，合法返回 None。"""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        return f"URL 格式非法：{exc}"

    if parsed.scheme not in {"http", "https"}:
        return f"只支持 http/https，收到：{url}"

    raw_host = parsed.host
    if not raw_host:
        return f"URL 缺少主机名：{url}"

    host = raw_host.rstrip(".").lower()
    if host in BLOCKED_HOSTS or host.endswith(".localhost"):
        return f"拒绝访问内部地址：{raw_host}"

    literal_ip = _parse_ip_literal(host)
    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            return f"拒绝访问非公网地址：{raw_host}"
        return None

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        resolved = await resolver(host, port)
    except OSError as exc:
        return f"域名解析失败（{raw_host}）：{exc}"

    if not resolved:
        return f"域名解析无结果：{raw_host}"

    for ip_text in resolved:
        resolved_ip = _parse_ip_literal(ip_text)
        if resolved_ip is None or _is_disallowed_ip(resolved_ip):
            return f"拒绝访问解析到非公网地址的目标：{raw_host} -> {ip_text}"
    return None


class HttpGetTool:
    """抓一个公网 URL 的文本内容。"""

    name: ClassVar[str] = "http_get"
    description: ClassVar[str] = (
        "对公网 URL 发起 GET 请求，返回状态码与响应体文本。仅支持 http/https。"
    )
    timeout: ClassVar[float] = 30.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "完整 URL，必须 http:// 或 https://"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        resolver: ResolverFn | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_body_bytes: int = MAX_BODY_BYTES,
        max_redirects: int = MAX_REDIRECTS,
    ) -> None:
        self._resolver: ResolverFn = resolver or _default_resolve
        self._transport = transport
        self._max_body_bytes = max_body_bytes
        self._max_redirects = max_redirects

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        current_url: str = args["url"]

        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(self.timeout),
                transport=self._transport,
            ) as client:
                for hop in range(self._max_redirects + 1):
                    rejection = await _validate_target_url(current_url, self._resolver)
                    if rejection is not None:
                        return ToolResult.failure(rejection)

                    async with client.stream("GET", current_url) as response:
                        location = response.headers.get("location")
                        if response.status_code in _REDIRECT_STATUSES and location:
                            if hop >= self._max_redirects:
                                return ToolResult.failure(
                                    f"重定向次数超过上限（{self._max_redirects}）"
                                )
                            current_url = str(response.url.join(location))
                            continue

                        chunks = bytearray()
                        truncated = False
                        async for chunk in response.aiter_bytes():
                            remaining = self._max_body_bytes - len(chunks)
                            if len(chunk) > remaining:
                                chunks.extend(chunk[:remaining])
                                truncated = True
                                break
                            chunks.extend(chunk)

                        encoding = response.encoding or "utf-8"
                        body = chunks.decode(encoding, errors="replace")
                        if truncated:
                            body += f"\n…（响应体超过 {self._max_body_bytes} 字节，已截断）"

                        return ToolResult.success(
                            {
                                "status_code": response.status_code,
                                "content_type": response.headers.get("content-type", ""),
                                "body": body,
                            }
                        )
        except httpx.HTTPError as exc:
            return ToolResult.failure(f"请求失败：{type(exc).__name__}: {exc}")

        return ToolResult.failure(f"重定向次数超过上限（{self._max_redirects}）")
