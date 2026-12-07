"""Optional HTTP tool bridging agentd tasks to contextd /v1/retrieve."""

from __future__ import annotations

from typing import Any, ClassVar

import httpx

from .base import ToolContext, ToolResult


class KnowledgeSearchTool:
    """Query a contextd service for hybrid-retrieved and packed knowledge."""

    name: ClassVar[str] = "knowledge_search"
    description: ClassVar[str] = (
        "查询外部 knowledge base（contextd 混合检索 + 重排 + 上下文压缩），"
        "返回带引用出处的紧凑上下文与 trace_id。仅当任务需要内部/领域文档事实时调用。"
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "description": "检索问题或关键词。",
            },
            "mode": {
                "type": "string",
                "enum": ["bm25_only", "dense_only", "hybrid", "hybrid_rerank"],
                "default": "hybrid_rerank",
            },
            "top_k": {
                "type": "integer",
                "minimum": 1,
                "maximum": 20,
                "default": 5,
            },
            "max_tokens": {
                "type": "integer",
                "minimum": 100,
                "maximum": 8000,
                "default": 1500,
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    }
    timeout: ClassVar[float] = 15.0

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        budget: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._budget = budget
        self._transport = transport

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolResult.failure("query 不能为空")

        payload = {
            "query": query,
            "mode": str(args.get("mode", "hybrid_rerank")),
            "top_k": int(args.get("top_k", 5)),
            "max_tokens": int(args.get("max_tokens", 1500)),
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Parent-Trace-ID": ctx.trace_id,
        }
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._budget),
                transport=self._transport,
            ) as client:
                resp = await client.post(
                    f"{self._base_url}/v1/retrieve",
                    json=payload,
                    headers=headers,
                )
        except httpx.TimeoutException:
            return ToolResult.failure(f"contextd 请求超时（{self._budget}s）")
        except httpx.HTTPError as exc:
            return ToolResult.failure(f"contextd 网络错误：{exc}")

        if resp.status_code >= 400:
            return ToolResult.failure(f"contextd 返回 HTTP {resp.status_code}：{resp.text[:200]}")

        try:
            data = resp.json()
        except ValueError as exc:
            return ToolResult.failure(f"contextd 响应 JSON 解析失败：{exc}")

        packed = data.get("packed_chunks", [])
        citations = [
            item.get("citation", "")
            for item in packed
            if isinstance(item, dict) and item.get("citation")
        ]
        return ToolResult.success(
            {
                "trace_id": data.get("trace_id", ""),
                "mode": data.get("mode", payload["mode"]),
                "context_text": data.get("context_text", ""),
                "citations": citations,
                "token_stats": data.get("token_stats", {}),
                "dropped_count": len(data.get("dropped_chunks", [])),
            }
        )
