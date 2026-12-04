"""Deterministic model adapter for the Phase 2 local smoke task."""

import json
from typing import Any

from ..agent.llm import LLMResponse, Message, ToolCall


class LocalLLM:
    async def chat(
        self, messages: list[Message], tools: list[dict[str, Any]] | None = None
    ) -> LLMResponse:
        last = messages[-1]
        if last.role == "tool":
            content = last.content or ""
            if content.startswith("错误："):
                raise RuntimeError(content)
            data = json.loads(content)
            if data["exit_code"] != 0:
                raise RuntimeError("无法读取当前任务工作目录")
            return LLMResponse(content=data["stdout"].strip() or "当前任务工作目录为空。")

        instruction = (last.content or "").strip().rstrip("。.!！")
        if instruction.casefold() not in {
            "列出当前目录的文件",
            "列出当前目录文件",
            "list files in the current directory",
        }:
            raise ValueError("本地执行器仅支持列出当前目录的文件")
        return LLMResponse(
            tool_calls=[ToolCall(id="list-files", name="shell", arguments={"cmd": "ls -1A"})]
        )
