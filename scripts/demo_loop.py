#!/usr/bin/env python3
"""阶段 1 的可视化演示：不用真模型，用脚本化的假 LLM 跑一遍完整循环。

跑法：
    ./.venv/bin/python scripts/demo_loop.py

它会展示一次「模型调工具 → 工具失败 → 模型换工具 → 收尾」的完整过程，
每个事件都打到 stdout，方便肉眼确认循环逻辑是对的。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from typing import Any

from agentd.agent.llm import LLMResponse, Message, ToolCall
from agentd.agent.loop import run_agent
from agentd.tools.base import ToolContext
from agentd.tools.builtin import build_default_registry


class ScriptedLLM:
    """按预设剧本回应，模拟一个会自我纠错的模型。"""

    def __init__(self) -> None:
        self._script = [
            # 第一轮：想读一个不存在的文件
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="fs_read",
                        arguments={"path": "config.json"},
                    )
                ]
            ),
            # 第二轮：读不到就自己写一个
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="fs_write",
                        arguments={"path": "config.json", "content": '{"retries": 3}'},
                    )
                ]
            ),
            # 第三轮：写完再读回来确认
            LLMResponse(
                tool_calls=[
                    ToolCall(id="c3", name="fs_read", arguments={"path": "config.json"})
                ]
            ),
            # 第四轮：收尾
            LLMResponse(content="已创建 config.json，内容为 {\"retries\": 3}"),
        ]
        self._idx = 0

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if self._idx >= len(self._script):
            return LLMResponse(content="（剧本用尽）")
        resp = self._script[self._idx]
        self._idx += 1
        return resp


async def main() -> int:
    registry = build_default_registry()
    print(f"已注册工具：{[t.name for t in registry.all()]}\n")

    with tempfile.TemporaryDirectory() as tmp:
        ctx = ToolContext(task_id="demo", trace_id="demo-trace", workdir=Path(tmp))

        async def emit(kind: str, payload: dict[str, Any]) -> None:
            if kind == "tool_call":
                print(f"  → 调用 {payload['name']} {payload['args']}")
            elif kind == "tool_result":
                status = "成功" if payload["ok"] else "失败"
                print(f"  ← {payload['name']} {status}")
            elif kind == "tool_error":
                print(f"  ← {payload['name']} 错误（{payload['reason']}）")
            elif kind == "turn_start":
                print(f"[第 {payload['turn'] + 1} 轮]")

        result = await run_agent(
            "在 workdir 里创建一个 config.json，然后确认内容",
            registry,
            ScriptedLLM(),
            ctx,
            emit=emit,
        )

        print(f"\n最终回答：{result}")
        print(f"产出文件：{(Path(tmp) / 'config.json').read_text(encoding='utf-8')}")

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
