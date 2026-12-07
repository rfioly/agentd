"""OpenAI 兼容客户端、token 指标/预算与畸形工具参数回灌测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest

from agentd.agent.llm import LLMResponse, Message, TokenUsage, ToolCall
from agentd.agent.loop import TokenBudgetExceeded, run_agent
from agentd.agent.openai_llm import LLMRequestError, LLMResponseError, OpenAICompatibleLLM
from agentd.agent.registry import ToolRegistry
from agentd.config import Settings
from agentd.core.metrics import WORKER_REGISTRY
from agentd.tools.base import ToolContext, ToolResult
from agentd.worker.llm_factory import build_worker_llm
from agentd.worker.local_llm import LocalLLM


class EchoTool:
    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "回显输入文本"
    timeout: ClassVar[float] = 5.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success({"echoed": args["text"]})


def _token_metric(direction: str) -> float:
    val = WORKER_REGISTRY.get_sample_value("agent_llm_tokens_total", {"direction": direction})
    return float(val) if val is not None else 0.0


async def test_openai_llm_parses_content_and_usage() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "完成。"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
            },
        )

    client = OpenAICompatibleLLM(
        base_url="https://api.example.com/v1",
        api_key="sk-test-secret",
        model="deepseek-chat",
        transport=httpx.MockTransport(handler),
    )
    try:
        resp = await client.chat([Message(role="user", content="你好")])
    finally:
        await client.aclose()

    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test-secret"
    assert captured["body"]["model"] == "deepseek-chat"
    assert resp.content == "完成。"
    assert not resp.wants_tools
    assert resp.usage == TokenUsage(prompt_tokens=120, completion_tokens=35, total_tokens=155)


async def test_openai_llm_retries_on_429_and_503() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate"})
        if attempts == 2:
            return httpx.Response(503, text="upstream overloaded")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]},
        )

    client = OpenAICompatibleLLM(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-4o-mini",
        max_retries=2,
        retry_base_delay=0.005,
        transport=httpx.MockTransport(handler),
    )
    try:
        resp = await client.chat([Message(role="user", content="ping")])
    finally:
        await client.aclose()

    assert attempts == 3
    assert resp.content == "ok"


async def test_openai_llm_does_not_retry_401_and_hides_key() -> None:
    attempts = 0
    secret = "sk-never-leak-this-key"

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    client = OpenAICompatibleLLM(
        base_url="https://api.example.com/v1",
        api_key=secret,
        model="gpt-4o-mini",
        max_retries=3,
        retry_base_delay=0.001,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(LLMRequestError) as exc_info:
            await client.chat([Message(role="user", content="ping")])
    finally:
        await client.aclose()

    assert attempts == 1
    assert exc_info.value.status_code == 401
    assert secret not in str(exc_info.value)


async def test_openai_llm_rejects_broken_top_level_response() -> None:
    client = OpenAICompatibleLLM(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-4o-mini",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"choices": []})),
    )
    try:
        with pytest.raises(LLMResponseError):
            await client.chat([Message(role="user", content="ping")])
    finally:
        await client.aclose()


async def test_malformed_tool_arguments_fed_back_and_recovered(tmp_path: Path) -> None:
    turn = 0
    seen_messages: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn
        body = json.loads(request.content.decode("utf-8"))
        seen_messages.append(body["messages"])
        turn += 1
        if turn == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {"name": "echo", "arguments": '{"text": '},
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
                },
            )
        if turn == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-2",
                                        "type": "function",
                                        "function": {
                                            "name": "echo",
                                            "arguments": json.dumps({"text": "fixed"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 15, "total_tokens": 95},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "结果：fixed"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112},
            },
        )

    registry = ToolRegistry()
    registry.register(EchoTool())
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, payload: dict[str, Any]) -> None:
        events.append((event_type, payload))

    before_prompt = _token_metric("prompt")
    before_completion = _token_metric("completion")

    client = OpenAICompatibleLLM(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-4o-mini",
        transport=httpx.MockTransport(handler),
    )
    try:
        result = await run_agent(
            "帮我回显 fixed",
            registry,
            client,
            ToolContext("t1", "tr1", tmp_path),
            emit=emit,
        )
    finally:
        await client.aclose()

    assert result == "结果：fixed"
    assert any(ev == "tool_error" and payload.get("reason") == "bad_args" for ev, payload in events)
    assert any(
        m.get("role") == "tool" and "JSON 解析失败" in (m.get("content") or "")
        for m in seen_messages[1]
    )
    assert _token_metric("prompt") - before_prompt == 230
    assert _token_metric("completion") - before_completion == 37
    turn_ends = [payload for ev, payload in events if ev == "turn_end"]
    assert turn_ends[-1]["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 12,
        "total_tokens": 112,
    }


async def test_run_agent_enforces_token_budget(tmp_path: Path) -> None:
    class HungryLLM:
        async def chat(
            self, messages: list[Message], tools: list[dict[str, Any]] | None = None
        ) -> LLMResponse:
            return LLMResponse(
                tool_calls=[ToolCall(id="c1", name="echo", arguments={"text": "x"})],
                usage=TokenUsage(prompt_tokens=600, completion_tokens=500, total_tokens=1100),
            )

    registry = ToolRegistry()
    registry.register(EchoTool())
    with pytest.raises(TokenBudgetExceeded):
        await run_agent(
            "burn",
            registry,
            HungryLLM(),
            ToolContext("t2", "tr2", tmp_path),
            max_total_tokens=1000,
        )


async def test_build_worker_llm_factory() -> None:
    local = build_worker_llm(Settings(_env_file=None, llm_provider="local"))
    assert isinstance(local, LocalLLM)

    with pytest.raises(ValueError, match="LLM_API_KEY"):
        build_worker_llm(Settings(_env_file=None, llm_provider="openai", llm_api_key=""))

    remote = build_worker_llm(
        Settings(
            _env_file=None,
            llm_provider="openai",
            llm_base_url="https://api.deepseek.com/v1",
            llm_api_key="sk-demo",
            llm_model="deepseek-chat",
        )
    )
    assert isinstance(remote, OpenAICompatibleLLM)
    await remote.aclose()
