"""LLM 客户端抽象与消息类型。

定义协议与消息模型，让 Agent 循环可以脱离网络单测——既支持确定性 LocalLLM 桩，
也支持 OpenAI 兼容真实模型客户端（见 openai_llm.py）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(slots=True)
class TokenUsage:
    """单次 LLM 调用的 token 统计。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(slots=True)
class ToolCall:
    """模型请求调用一个工具。"""

    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str | None = None
    parse_error: str | None = None


@dataclass(slots=True)
class LLMResponse:
    """模型一次响应。要么有 content（结束），要么有 tool_calls（继续）。"""

    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: TokenUsage | None = None

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@dataclass(slots=True)
class Message:
    """对话消息。role 是 openai 的四种：system / user / assistant / tool。"""

    role: str
    content: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.content is not None:
            out["content"] = self.content
        if self.tool_call_id is not None:
            out["tool_call_id"] = self.tool_call_id
        if self.tool_calls:
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {
                        "name": c.name,
                        "arguments": (
                            c.raw_arguments if c.raw_arguments is not None else _dumps(c.arguments)
                        ),
                    },
                }
                for c in self.tool_calls
            ]
        return out


def _dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


@runtime_checkable
class LLM(Protocol):
    """模型客户端。实现方负责重试、限流等，循环层不管这些。"""

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse: ...
