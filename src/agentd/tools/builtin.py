"""默认工具集的装配。

单独成文件是为了避开循环导入：`tools/__init__.py` 只导出协议层，
装配逻辑放这里，谁需要谁 import。
"""

from __future__ import annotations

from ..agent.registry import ToolRegistry
from ..config import Settings
from ..sandbox.docker_sandbox import DockerSandbox
from .fs_read import FsReadTool
from .fs_write import FsWriteTool
from .http_get import HttpGetTool
from .knowledge_search import KnowledgeSearchTool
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


def build_registry(settings: Settings, sandbox: DockerSandbox | None = None) -> ToolRegistry:
    """按配置构建工具注册表；仅当 contextd_url 与 contextd_api_key 非空时挂载 knowledge_search。"""
    registry = build_default_registry(sandbox)
    url = (settings.contextd_url or "").strip()
    key = (settings.contextd_api_key or "").strip()
    if url and key:
        registry.register(KnowledgeSearchTool(url, key, budget=settings.contextd_timeout_budget))
    return registry
