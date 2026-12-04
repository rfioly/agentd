"""补一个「循环内取消」测试。

手册的验收清单里明确列了这一项，之前漏了。取消与超时的区别很关键：
取消必须**冒泡出循环**（任务被用户中止），超时只是回灌给模型（工具慢而已）。
如果把 CancelledError 也吞成一条 tool 消息，任务被取消后循环还会继续跑下一轮。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, ClassVar

import pytest

from agentd.agent.llm import LLMResponse, Message, ToolCall
from agentd.agent.loop import run_agent
from agentd.agent.registry import ToolRegistry
from agentd.tools.base import ToolContext, ToolResult


class HangingTool:
    """一直挂着，等外部取消。"""

    name = "hang"
    description = "挂起"
    timeout = 60.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        await asyncio.sleep(60)
        return ToolResult.success("不该到这里")


class OneShotLLM:
    """只吐一次工具调用。"""

    def __init__(self) -> None:
        self.calls = 0

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        self.calls += 1
        return LLMResponse(tool_calls=[ToolCall(id="c1", name="hang", arguments={})])


async def test_cancel_propagates_out_of_loop(tmp_path: Path) -> None:
    """取消必须冒泡，不能被吞成 tool 消息。"""
    reg = ToolRegistry()
    reg.register(HangingTool())
    ctx = ToolContext(task_id="t", trace_id="tr", workdir=tmp_path)
    llm = OneShotLLM()

    task = asyncio.create_task(run_agent("挂住", reg, llm, ctx))
    await asyncio.sleep(0.1)  # 让它跑到工具里
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    # 只调了一次模型：说明取消之后没有再进下一轮
    assert llm.calls == 1
