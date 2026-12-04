"""Agent 循环测试。

用脚本化的 FakeLLM 驱动，不调真模型。这样每个分支都是确定的、毫秒级的，
而且能精确构造「模型第一次调错工具、第二次改对」这种真实但难复现的序列。
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar

import pytest

from agentd.agent.llm import LLMResponse, Message, ToolCall
from agentd.agent.loop import MaxTurnsExceeded, run_agent
from agentd.agent.registry import ToolRegistry
from agentd.tools.base import ToolContext, ToolResult


class FakeLLM:
    """按顺序吐出预设响应，并记录每次收到的消息。"""

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[list[Message]] = []

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        self.calls.append(list(messages))
        if not self._responses:
            raise AssertionError("FakeLLM 的预设响应已用尽，说明循环多跑了一轮")
        return self._responses.pop(0)


class EchoTool:
    """回显参数，用于验证正常路径。"""

    name: ClassVar[str] = "echo"
    description: ClassVar[str] = "回显"
    timeout: ClassVar[float] = 5.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success(args["text"])


class BoomTool:
    """总是失败，用于验证「工具报错后模型换路径」。"""

    name: ClassVar[str] = "boom"
    description: ClassVar[str] = "总是失败"
    timeout: ClassVar[float] = 5.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.failure("故意失败")


class SlowTool:
    """睡够久，用于验证超时。"""

    name: ClassVar[str] = "slow"
    description: ClassVar[str] = "很慢"
    timeout: ClassVar[float] = 0.05
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        await asyncio.sleep(5)
        return ToolResult.success("不该到这里")


class CrashTool:
    """抛异常，验证兜底不炸整个循环。"""

    name: ClassVar[str] = "crash"
    description: ClassVar[str] = "抛异常"
    timeout: ClassVar[float] = 5.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raise RuntimeError("内部炸了")


@pytest.fixture
def ctx(tmp_path: Any) -> ToolContext:
    return ToolContext(task_id="t1", trace_id="tr1", workdir=tmp_path)


@pytest.fixture
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(EchoTool())
    reg.register(BoomTool())
    reg.register(SlowTool())
    reg.register(CrashTool())
    return reg


def call(name: str, args: dict[str, Any], call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=args)


def last_tool_msg(messages: list[Message]) -> Message:
    """取最后一条 tool 消息。

    不能取 [0]：历史里累积着前面几轮的工具结果，取第一条永远拿到最旧的那条。
    """
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert tool_msgs, "消息里没有任何 tool 角色"
    return tool_msgs[-1]


async def test_normal_finish(registry: ToolRegistry, ctx: ToolContext) -> None:
    """模型直接给出答案，一轮结束。"""
    llm = FakeLLM([LLMResponse(content="完成了")])
    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.append((kind, payload))

    result = await run_agent("做点事", registry, llm, ctx, emit=emit)

    assert result == "完成了"
    assert len(llm.calls) == 1
    assert [e[0] for e in events] == ["turn_start", "turn_end"]


async def test_tool_then_finish(registry: ToolRegistry, ctx: ToolContext) -> None:
    """调一次工具再收尾，工具结果要出现在下一轮的消息里。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("echo", {"text": "你好"})]),
            LLMResponse(content="收到你好"),
        ]
    )

    result = await run_agent("回显", registry, llm, ctx)

    assert result == "收到你好"
    msg = last_tool_msg(llm.calls[1])
    assert msg.content == "你好"
    assert msg.tool_call_id == "c1"


async def test_tool_failure_model_switches(
    registry: ToolRegistry, ctx: ToolContext
) -> None:
    """工具失败后，错误文本回灌，模型换另一个工具成功。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("boom", {}, "c1")]),
            LLMResponse(tool_calls=[call("echo", {"text": "换路了"}, "c2")]),
            LLMResponse(content="好了"),
        ]
    )

    result = await run_agent("先失败再成功", registry, llm, ctx)

    assert result == "好了"
    # 第 2 轮看到的是失败
    assert last_tool_msg(llm.calls[1]).content == "错误：故意失败"
    # 第 3 轮看到的是换路后的成功
    assert last_tool_msg(llm.calls[2]).content == "换路了"


async def test_unknown_tool(registry: ToolRegistry, ctx: ToolContext) -> None:
    """不存在的工具名 → 回灌错误并列出可用工具，不抛异常。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("no_such_tool", {})]),
            LLMResponse(content="我改用别的"),
        ]
    )

    result = await run_agent("调错工具", registry, llm, ctx)

    assert result == "我改用别的"
    content = last_tool_msg(llm.calls[1]).content or ""
    assert "未知工具 no_such_tool" in content
    assert "echo" in content


async def test_bad_args(registry: ToolRegistry, ctx: ToolContext) -> None:
    """参数不合法 → 回灌具体是哪个字段错了。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("echo", {"wrong": 1})]),
            LLMResponse(content="我改参数"),
        ]
    )

    result = await run_agent("参数错", registry, llm, ctx)

    assert result == "我改参数"
    content = last_tool_msg(llm.calls[1]).content or ""
    assert "参数不合法" in content
    assert "text" in content


async def test_tool_timeout(registry: ToolRegistry, ctx: ToolContext) -> None:
    """工具超时 → 回灌超时信息，循环继续。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("slow", {})]),
            LLMResponse(content="超时了我换个办法"),
        ]
    )

    result = await run_agent("慢工具", registry, llm, ctx)

    assert result == "超时了我换个办法"
    assert "超时" in (last_tool_msg(llm.calls[1]).content or "")


async def test_tool_crash_does_not_kill_loop(
    registry: ToolRegistry, ctx: ToolContext
) -> None:
    """工具抛异常 → 兜底成错误文本，循环不崩。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("crash", {})]),
            LLMResponse(content="工具坏了"),
        ]
    )

    result = await run_agent("炸了", registry, llm, ctx)

    assert result == "工具坏了"
    content = last_tool_msg(llm.calls[1]).content or ""
    assert "RuntimeError" in content
    assert "内部炸了" in content


async def test_max_turns(registry: ToolRegistry, ctx: ToolContext) -> None:
    """模型一直调工具不收敛 → MaxTurnsExceeded。"""
    responses = [
        LLMResponse(tool_calls=[call("echo", {"text": "再来"}, f"c{i}")])
        for i in range(3)
    ]
    llm = FakeLLM(responses)

    with pytest.raises(MaxTurnsExceeded, match="超过最大轮数 3"):
        await run_agent("永远不结束", registry, llm, ctx, max_turns=3)


async def test_assistant_tool_calls_recorded(
    registry: ToolRegistry, ctx: ToolContext
) -> None:
    """assistant 的 tool_calls 必须进历史，否则模型会重复请求同一工具。"""
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("echo", {"text": "x"})]),
            LLMResponse(content="结束"),
        ]
    )

    await run_agent("检查历史", registry, llm, ctx)

    assistant_msgs = [m for m in llm.calls[1] if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert len(assistant_msgs[0].tool_calls) == 1
    assert assistant_msgs[0].tool_calls[0].name == "echo"


async def test_trim_keeps_recent_and_caps_single(
    registry: ToolRegistry, ctx: ToolContext
) -> None:
    """超长工具结果被截断，且截断提示里带原始字符数。"""
    from agentd.agent.context import trim_messages

    long_text = "x" * 5000
    llm = FakeLLM(
        [
            LLMResponse(tool_calls=[call("echo", {"text": long_text})]),
            LLMResponse(content="好"),
        ]
    )

    await run_agent("长结果", registry, llm, ctx)

    content = last_tool_msg(llm.calls[1]).content or ""
    assert len(content) < 2200
    assert "已截断，共 5000 字符" in content

    # 直接验证 trim_messages 不修改入参
    original = [Message(role="tool", content=long_text, tool_call_id="c1")]
    trimmed = trim_messages(original, max_chars=100)
    assert len(original[0].content or "") == 5000
    assert len(trimmed[0].content or "") < 200
