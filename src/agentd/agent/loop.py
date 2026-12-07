"""Agent 执行循环。

一条纪律贯穿全文件：**循环层不抛异常给用户看**，除了 MaxTurnsExceeded。
工具失败、参数不合法、工具名不认识、超时——全部以 tool 消息回灌给模型，
让模型自己决定下一步。这是 Agent 与「一堆 if/else 调用函数」的本质区别：
错误是对话的一部分，不是控制流的终点。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

import jsonschema
import structlog

from ..core.metrics import (
    llm_calls_total,
    llm_duration,
    llm_tokens_total,
    tool_calls_total,
    tool_duration,
)
from ..tools.base import ToolContext, ToolResult
from .context import trim_messages
from .llm import LLM, LLMResponse, Message, ToolCall
from .registry import ToolRegistry

log = structlog.get_logger(__name__)

_MAX_UNKNOWN_TOOL_LABELS = 32
_TOOL_LABEL_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_unknown_tool_labels: set[str] = set()


def _unknown_tool_label(name: str) -> str:
    # Tool names from model output cannot create an unbounded series of label values.
    if _TOOL_LABEL_PATTERN.fullmatch(name) is None:
        return "unknown"
    if name in _unknown_tool_labels:
        return name
    if len(_unknown_tool_labels) < _MAX_UNKNOWN_TOOL_LABELS:
        _unknown_tool_labels.add(name)
        return name
    return "unknown"


EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]
"""事件回调。服务层用它持久化事件与工具结果。"""


class MaxTurnsExceeded(RuntimeError):
    """超过最大轮数仍未收敛。

    属于循环终止异常：意味着任务本身失败了，上层需要把任务标成 failed。
    """


class TokenBudgetExceeded(RuntimeError):
    """单次任务累计 token 消耗超过上限。"""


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
    try:
        return json.dumps(result.data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(result.data)


def _event_tool_data(data: object) -> object:
    # Preserve structured tool results and render non-JSON values as text.
    try:
        result: object = json.loads(json.dumps(data, default=str, allow_nan=False))
    except (TypeError, ValueError):
        return str(data)
    return result


async def run_agent(
    task_input: str,
    registry: ToolRegistry,
    llm: LLM,
    ctx: ToolContext,
    *,
    system_prompt: str = "你是一个能调用工具的助手。需要外部信息时调用工具，不要编造。",
    max_turns: int = 12,
    max_total_tokens: int | None = None,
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
    cumulative_tokens = 0

    for turn in range(max_turns):
        await emit_fn("turn_start", {"turn": turn})
        prompt = trim_messages(messages)
        llm_started = monotonic()
        try:
            response: LLMResponse = await llm.chat(prompt, schemas)
        except Exception:
            llm_calls_total.labels(outcome="error").inc()
            llm_duration.labels(outcome="error").observe(monotonic() - llm_started)
            raise
        llm_calls_total.labels(outcome="ok").inc()
        llm_duration.labels(outcome="ok").observe(monotonic() - llm_started)

        usage_payload: dict[str, int] | None = None
        if response.usage is not None:
            if response.usage.prompt_tokens > 0:
                llm_tokens_total.labels(direction="prompt").inc(response.usage.prompt_tokens)
            if response.usage.completion_tokens > 0:
                llm_tokens_total.labels(direction="completion").inc(
                    response.usage.completion_tokens
                )
            turn_total = (
                response.usage.total_tokens
                if response.usage.total_tokens > 0
                else response.usage.prompt_tokens + response.usage.completion_tokens
            )
            cumulative_tokens += turn_total
            usage_payload = response.usage.to_dict()

        if max_total_tokens is not None and cumulative_tokens > max_total_tokens:
            end_payload: dict[str, Any] = {"turn": turn, "final": False, "budget_exceeded": True}
            if usage_payload is not None:
                end_payload["usage"] = usage_payload
            await emit_fn("turn_end", end_payload)
            raise TokenBudgetExceeded(
                f"任务 token 用量 {cumulative_tokens} 超过上限 {max_total_tokens}"
            )

        if not response.wants_tools:
            # 没有工具调用 = 模型认为可以收尾了
            final = response.content or ""
            final_payload: dict[str, Any] = {"turn": turn, "final": True}
            if usage_payload is not None:
                final_payload["usage"] = usage_payload
            await emit_fn("turn_end", final_payload)
            return final

        # 先把 assistant 的工具调用意图记进历史，否则下一轮模型看不到
        # 自己请求过什么，会重复请求同一个工具。
        messages.append(
            Message(role="assistant", content=response.content, tool_calls=response.tool_calls)
        )

        for call in response.tool_calls:
            messages.append(await _execute_call(call, registry, ctx, emit_fn))

        step_payload: dict[str, Any] = {"turn": turn, "final": False}
        if usage_payload is not None:
            step_payload["usage"] = usage_payload
        await emit_fn("turn_end", step_payload)

    raise MaxTurnsExceeded(f"超过最大轮数 {max_turns}，任务未收敛")


async def _execute_call(
    call: ToolCall,
    registry: ToolRegistry,
    ctx: ToolContext,
    emit: EmitFn,
) -> Message:
    """执行单个工具调用，永远返回一条 tool 消息，不抛异常。"""
    await emit("tool_call", {"id": call.id, "name": call.name, "args": call.arguments})
    started = monotonic()
    tool = registry.get(call.name)
    metric_label = tool.name if tool is not None else _unknown_tool_label(call.name)

    def record(outcome: str) -> None:
        elapsed = monotonic() - started
        tool_calls_total.labels(tool=metric_label, status=outcome).inc()
        tool_duration.labels(tool=metric_label).observe(elapsed)
        log.info(
            "tool_finished",
            tool=call.name,
            trace_id=ctx.trace_id,
            outcome=outcome,
            duration_ms=round(elapsed * 1000, 2),
        )

    async def error_message(reason: str, message: str) -> Message:
        record(reason)
        await emit(
            "tool_error", {"id": call.id, "name": call.name, "reason": reason, "error": message}
        )
        return Message(role="tool", content=message, tool_call_id=call.id)

    if tool is None:
        available = ", ".join(t.name for t in registry.all())
        return await error_message(
            "unknown_tool", f"错误：未知工具 {call.name}，可用工具：{available}"
        )

    if call.parse_error is not None:
        return await error_message("bad_args", f"错误：参数 JSON 解析失败（{call.parse_error}）")

    validation_error = _validate(tool.parameters, call.arguments)
    if validation_error is not None:
        return await error_message("bad_args", f"错误：参数不合法（{validation_error}）")

    try:
        # Docker tools enforce the execution deadline and return cleanup metadata.
        execution_limit = None if getattr(tool, "manages_timeout", False) else tool.timeout
        async with asyncio.timeout(execution_limit):
            result = await tool.run(call.arguments, ctx)
    except TimeoutError:
        return await error_message("timeout", f"错误：工具 {call.name} 超时（{tool.timeout}s）")
    except asyncio.CancelledError:
        # 取消要往上冒泡，不能被吞成一条 tool 消息。
        raise
    except Exception as exc:
        log.warning("tool_crashed", tool=call.name, exc_info=exc)
        return await error_message(
            "exception", f"错误：工具 {call.name} 抛出异常 {type(exc).__name__}: {exc}"
        )

    if result.ok:
        outcome = "ok"
    elif isinstance(result.data, dict) and result.data.get("timed_out") is True:
        outcome = "timeout"
    else:
        outcome = "error"
    record(outcome)
    await emit(
        "tool_result",
        {
            "id": call.id,
            "name": call.name,
            "ok": result.ok,
            "result": _event_tool_data(result.data),
            "error": None if result.ok else result.error or "未知错误",
        },
    )
    return Message(role="tool", content=_render_result(result), tool_call_id=call.id)
