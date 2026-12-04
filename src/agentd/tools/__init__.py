"""工具包。

**这里只导出 base**，不 import 注册表，也不 import 具体工具。
原因：`agentd.agent.registry` 需要 `agentd.tools.base`，而 import 子模块会先
执行本文件——如果本文件反过来 import 注册表，就形成
`tools.__init__ → agent.registry → tools.base → tools.__init__` 的循环，
表现为 `ModuleNotFoundError: No module named 'agentd.agent.base'`（报错位置
极具误导性，实际坏在循环导入）。

具体工具的装配放在 `agentd.tools.builtin`，由调用方显式 import。
"""

from __future__ import annotations

from .base import Tool, ToolContext, ToolResult, resolve_in_workdir

__all__ = [
    "Tool",
    "ToolContext",
    "ToolResult",
    "resolve_in_workdir",
]
