"""LLM 客户端抽象与消息类型。

真实实现（阶段 2 之后接）走 OpenAI 兼容接口。这里只定义协议，让 Agent
循环可以脱离网络单测——用一个脚本化的 FakeLLM 就能覆盖所有分支。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(slots=True)
class ToolCall:
    """模型请求调用一个工具。"""

    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class LLMResponse:
    """模型一次响应。要么有 content（结束），要么有 tool_calls（继续）。"""

    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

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
                        "arguments": _dumps(c.arguments),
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
