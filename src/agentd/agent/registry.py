"""工具注册表。

重名注册直接抛 ValueError 而不是覆盖：工具名是模型选择工具的唯一依据，
两个工具叫同一个名字，模型永远只能碰到其中一个，而且没有任何报错——
这种 bug 在线上表现为「某个功能就是不生效」，查起来极其费时。

注意 import 路径是 `..tools.base` 不是 `.base`：Tool 协议住在 tools 包里，
agent 包只负责调度。写错成 `.base` 时报的是
`No module named 'agentd.agent.base'`，位置具有误导性。
"""

from __future__ import annotations

from typing import Any

from ..tools.base import Tool


class ToolRegistry:
    """工具集合。按注册顺序保存，便于模型稳定地看到同样的顺序。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"工具名重复：{tool.name}")
        if not tool.name.isidentifier():
            raise ValueError(f"工具名必须是合法标识符：{tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def all(self) -> list[Tool]:
        return list(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def schemas(self) -> list[dict[str, Any]]:
        """OpenAI function-calling 格式的工具描述列表。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in self._tools.values()
        ]
