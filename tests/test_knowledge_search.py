"""Tests for optional contextd KnowledgeSearchTool and registry gating."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from agentd.config import Settings
from agentd.tools.base import ToolContext
from agentd.tools.builtin import build_default_registry, build_registry
from agentd.tools.knowledge_search import KnowledgeSearchTool


def test_registry_gating_for_knowledge_search() -> None:
    default_reg = build_default_registry()
    assert len(default_reg) == 5
    assert "knowledge_search" not in default_reg

    unconfigured = build_registry(Settings())
    assert len(unconfigured) == 5
    assert "knowledge_search" not in unconfigured

    configured = build_registry(
        Settings(contextd_url="http://127.0.0.1:8010", contextd_api_key="ctx-dev-key")
    )
    assert len(configured) == 6
    assert "knowledge_search" in configured


async def test_knowledge_search_success_and_headers(tmp_path: Path) -> None:
    captured_headers: dict[str, str] = {}
    captured_body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal captured_headers, captured_body
        captured_headers = dict(request.headers)
        captured_body = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "trace_id": "ctx-trace-999",
                "mode": "hybrid_rerank",
                "context_text": "[nebula.md] port=19472",
                "packed_chunks": [{"citation": "[nebula.md | #1 | chars 0..20]"}],
                "dropped_chunks": [{"chunk_id": "c2", "reason": "budget_exceeded"}],
                "token_stats": {"packed_tokens_total": 18},
            },
        )

    tool = KnowledgeSearchTool(
        "http://127.0.0.1:8010",
        "ctx-secret",
        transport=httpx.MockTransport(handler),
    )
    ctx = ToolContext(task_id="t1", trace_id="agent-trace-1", workdir=tmp_path)
    res = await tool.run({"query": "Nebula port"}, ctx)
    assert res.ok is True
    assert res.data["trace_id"] == "ctx-trace-999"
    assert res.data["citations"] == ["[nebula.md | #1 | chars 0..20]"]
    assert res.data["dropped_count"] == 1
    assert captured_headers.get("authorization") == "Bearer ctx-secret"
    assert captured_headers.get("x-parent-trace-id") == "agent-trace-1"
    assert "x-trace-id" not in captured_headers
    assert captured_body["query"] == "Nebula port"


async def test_knowledge_search_handles_http_errors_and_timeout(tmp_path: Path) -> None:
    ctx = ToolContext(task_id="t2", trace_id="agent-trace-2", workdir=tmp_path)

    for status in (401, 500):
        tool = KnowledgeSearchTool(
            "http://127.0.0.1:8010",
            "bad-key",
            transport=httpx.MockTransport(
                lambda _req, code=status: httpx.Response(code, text="error body")
            ),
        )
        res = await tool.run({"query": "hello"}, ctx)
        assert res.ok is False
        assert res.error is not None and f"HTTP {status}" in res.error

    def raise_timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    timeout_tool = KnowledgeSearchTool(
        "http://127.0.0.1:8010",
        "ctx-key",
        budget=0.5,
        transport=httpx.MockTransport(raise_timeout),
    )
    t_res = await timeout_tool.run({"query": "hello"}, ctx)
    assert t_res.ok is False
    assert t_res.error is not None and "超时" in t_res.error
