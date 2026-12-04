"""Agent 执行循环。

一条纪律贯穿全文件：**循环层不抛异常给用户看**，除了 MaxTurnsExceeded。
工具失败、参数不合法、工具名不认识、超时——全部以 tool 消息回灌给模型，
让模型自己决定下一步。这是 Agent 与「一堆 if/else 调用函数」的本质区别：
错误是对话的一部分，不是控制流的终点。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import jsonschema
import structlog

from ..tools.base import ToolContext, ToolResult
from .context import trim_messages
from .llm import LLM, LLMResponse, Message, ToolCall
from .registry import ToolRegistry

log = structlog.get_logger(__name__)

EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]
"""事件回调。阶段 2 会把它接到 Redis pub/sub，现在只用于测试断言。"""


class MaxTurnsExceeded(RuntimeError):
    """超过最大轮数仍未收敛。

    这是唯一允许冒泡出循环的异常：它意味着任务本身失败了，上层需要把
    任务标成 failed，而不是让模型继续瞎试。
    """


async def _noop_emit(event_type: str, payload: dict[str, Any]) -> None:
    """默认 emit：什么都不做。让调用方不必每次都传一个空函数。"""


def _validate(tool_parameters: dict[str, Any], args: dict[str, Any]) -> str | None:
    """校验参数。返回错误文本，通过则返回 None。

    不用 jsonschema.validate（它抛异常），用 iter_errors 拿第一条错误：
    给模型的错误信息越短越准，它越容易一次改对。
    """
    validator = jsonschema.Draft202012Validator(tool_parameters)
    for error in validator.iter_errors(args):
        path = ".".join(str(p) for p in error.absolute_path) or "(根)"
        return f"{path}: {error.message}"
    return None


def _render_result(result: ToolResult) -> str:
    """把 ToolResult 变成回灌给模型的字符串。

    成功与失败都序列化成文本：模型读文本，不读 Python 对象。失败时明确
    写「错误：」前缀，比让模型从 JSON 里猜 ok 字段更可靠。
    """
    if not result.ok:
        return f"错误：{result.error or '未知错误'}"
    if result.data is None:
        return "成功（无输出）"
    if isinstance(result.data, str):
        return result.data
    import json

    try:
        return json.dumps(result.data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result.data)


async def run_agent(
    task_input: str,
    registry: ToolRegistry,
    llm: LLM,
    ctx: ToolContext,
    *,
    system_prompt: str = "你是一个能调用工具的助手。需要外部信息时调用工具，不要编造。",
    max_turns: int = 12,
    emit: EmitFn | None = None,
) -> str:
    """跑完一次 Agent 任务，返回最终文本。

    流程：模型响应 → 有 tool_calls 就逐个执行并回灌 → 没有 tool_calls 就
    说明模型认为任务结束了，返回 content。
    """
    emit_fn: EmitFn = emit or _noop_emit
    messages: list[Message] = [
        Message(role="system", content=system_prompt),
        Message(role="user", content=task_input),
    ]
    schemas = registry.schemas()

    for turn in range(max_turns):
        await emit_fn("turn_start", {"turn": turn})
        response: LLMResponse = await llm.chat(trim_messages(messages), schemas)

        if not response.wants_tools:
            # 没有工具调用 = 模型认为可以收尾了
            final = response.content or ""
            await emit_fn("turn_end", {"turn": turn, "final": True})
            return final

        # 先把 assistant 的工具调用意图记进历史，否则下一轮模型看不到
        # 自己请求过什么，会重复请求同一个工具。
        messages.append(
            Message(role="assistant", content=response.content, tool_calls=response.tool_calls)
        )

        for call in response.tool_calls:
            messages.append(await _execute_call(call, registry, ctx, emit_fn))

        await emit_fn("turn_end", {"turn": turn, "final": False})

    raise MaxTurnsExceeded(f"超过最大轮数 {max_turns}，任务未收敛")


async def _execute_call(
    call: ToolCall,
    registry: ToolRegistry,
    ctx: ToolContext,
    emit: EmitFn,
) -> Message:
    """执行单个工具调用，永远返回一条 tool 消息，不抛异常。"""
    await emit("tool_call", {"id": call.id, "name": call.name, "args": call.arguments})

    tool = registry.get(call.name)
    if tool is None:
        await emit("tool_error", {"id": call.id, "name": call.name, "reason": "unknown_tool"})
        available = ", ".join(t.name for t in registry.all())
        return Message(
            role="tool",
            content=f"错误：未知工具 {call.name}，可用工具：{available}",
            tool_call_id=call.id,
        )

    validation_error = _validate(tool.parameters, call.arguments)
    if validation_error is not None:
        await emit(
            "tool_error", {"id": call.id, "name": call.name, "reason": "bad_args"}
        )
        return Message(
            role="tool",
            content=f"错误：参数不合法（{validation_error}）",
            tool_call_id=call.id,
        )

    try:
        async with asyncio.timeout(tool.timeout):
            result = await tool.run(call.arguments, ctx)
    except TimeoutError:
        await emit("tool_error", {"id": call.id, "name": call.name, "reason": "timeout"})
        return Message(
            role="tool",
            content=f"错误：工具 {call.name} 超时（{tool.timeout}s）",
            tool_call_id=call.id,
        )
    except asyncio.CancelledError:
        # 取消要往上冒泡，不能被吞成一条 tool 消息——否则任务被取消后
        # 循环还会继续跑下一轮。
        raise
    except Exception as exc:  # 工具实现有 bug 时兜底，不让整个任务崩掉
        log.warning("tool_crashed", tool=call.name, exc_info=exc)
        await emit(
            "tool_error", {"id": call.id, "name": call.name, "reason": "exception"}
        )
        return Message(
            role="tool",
            content=f"错误：工具 {call.name} 抛出异常 {type(exc).__name__}: {exc}",
            tool_call_id=call.id,
        )

    await emit(
        "tool_result",
        {"id": call.id, "name": call.name, "ok": result.ok},
    )
    return Message(role="tool", content=_render_result(result), tool_call_id=call.id)
