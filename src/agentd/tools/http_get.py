"""HTTP GET 工具。

不做 POST / 不做鉴权 / 不做 cookie 罐：这些一旦放开，这个工具就变成了
「让模型替我发任意请求」的通道，而阶段 4 的沙箱才是应该承载它的地方。
现阶段只保留最窄的只读能力。
"""

from __future__ import annotations

from typing import Any, ClassVar

import httpx

from .base import ToolContext, ToolResult

MAX_BODY = 128 * 1024
"""响应体保留上限。"""

BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "169.254.169.254",  # 云元数据，SSRF 的经典靶子
        "metadata.google.internal",
    }
)


class HttpGetTool:
    """抓一个 URL 的文本内容。"""

    name: ClassVar[str] = "http_get"
    description: ClassVar[str] = "对 URL 发起 GET 请求，返回状态码与响应体文本。仅支持 http/https。"
    timeout: ClassVar[float] = 30.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "完整 URL，必须 http:// 或 https://"},
        },
        "required": ["url"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url: str = args["url"]

        if not url.startswith(("http://", "https://")):
            return ToolResult.failure(f"只支持 http/https，收到：{url}")

        host = httpx.URL(url).host
        if host in BLOCKED_HOSTS:
            return ToolResult.failure(f"拒绝访问内部地址：{host}")

        try:
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=httpx.Timeout(self.timeout),
            ) as client:
                response = await client.get(url)
        except httpx.HTTPError as exc:
            return ToolResult.failure(f"请求失败：{type(exc).__name__}: {exc}")

        body = response.text
        truncated = len(body) > MAX_BODY
        if truncated:
            body = body[:MAX_BODY] + f"\n…（响应体超过 {MAX_BODY} 字符，已截断）"

        return ToolResult.success(
            {
                "status_code": response.status_code,
                "content_type": response.headers.get("content-type", ""),
                "body": body,
            }
        )
