"""默认工具集的装配。

单独成文件是为了避开循环导入：`tools/__init__.py` 只导出协议层，
装配逻辑放这里，谁需要谁 import。
"""

from __future__ import annotations

from ..agent.registry import ToolRegistry
from ..sandbox.docker_sandbox import DockerSandbox
from .fs_read import FsReadTool
from .fs_write import FsWriteTool
from .http_get import HttpGetTool
from .python_exec import PythonExecTool
from .sandboxed import create_worker_sandbox
from .shell import ShellTool


def build_default_registry(sandbox: DockerSandbox | None = None) -> ToolRegistry:
    """注册阶段 1 的五个工具。

    顺序固定：模型在 schema 列表里看到的顺序每次都一样，否则同一份提示词
    会产出不同的工具选择，问题难以复现。
    """
    shared_sandbox = sandbox if sandbox is not None else create_worker_sandbox()
    registry = ToolRegistry()
    registry.register(FsReadTool())
    registry.register(FsWriteTool())
    registry.register(ShellTool(shared_sandbox))
    registry.register(HttpGetTool())
    registry.register(PythonExecTool(shared_sandbox))
    return registry
