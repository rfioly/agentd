"""trace_id：一次任务全链路一个 ID，跨 async 边界自动携带。

用 contextvar 而不是往每个函数传参：调用链有十几层，传参会污染所有签名，
而且中间任何一个 helper 忘了传就断了。contextvar 在 asyncio 里是按 task
隔离的，正好对应「一个请求 = 一个 task」的语义。
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar
from typing import Final

_trace_id: Final[ContextVar[str | None]] = ContextVar("trace_id", default=None)


def new_trace_id() -> str:
    """生成一个新的 trace_id（32 位 hex，无横线，方便贴日志）。"""
    return uuid.uuid4().hex


def set_trace_id(trace_id: str) -> None:
    _trace_id.set(trace_id)


def get_trace_id() -> str | None:
    return _trace_id.get()


def ensure_trace_id() -> str:
    """有就复用，没有就新建并绑定。"""
    current = _trace_id.get()
    if current is None:
        current = new_trace_id()
        _trace_id.set(current)
    return current


def clear_trace_id() -> None:
    _trace_id.set(None)
