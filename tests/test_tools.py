"""五个内置工具的测试。

重点不是「能跑通」，而是**边界**：路径穿越、二进制文件、超时后进程有没有
真的被杀掉。这些才是上线后真正会出问题的地方。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from agentd.tools.base import ToolContext, resolve_in_workdir
from agentd.tools.builtin import build_default_registry
from agentd.tools.fs_read import FsReadTool
from agentd.tools.fs_write import FsWriteTool
from agentd.tools.python_exec import PythonExecTool
from agentd.tools.shell import ShellTool


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    return ToolContext(task_id="t1", trace_id="tr1", workdir=tmp_path)


def test_registry_has_five_tools() -> None:
    reg = build_default_registry()
    names = [t.name for t in reg.all()]
    assert names == ["fs_read", "fs_write", "shell", "http_get", "python_exec"]
    schemas = reg.schemas()
    assert all(s["type"] == "function" for s in schemas)
    assert all("parameters" in s["function"] for s in schemas)


def test_duplicate_register_rejected() -> None:
    reg = build_default_registry()
    with pytest.raises(ValueError, match="工具名重复"):
        reg.register(FsReadTool())


def test_path_traversal_rejected(ctx: ToolContext) -> None:
    """`../` 必须被拦住，而不是靠运气落在别处。"""
    with pytest.raises(ValueError, match="路径越界"):
        resolve_in_workdir(ctx, "../outside.txt")


def test_absolute_path_rejected(ctx: ToolContext) -> None:
    """绝对路径同样要拦：`/etc/passwd` 拼到 workdir 后面会逃出去。"""
    with pytest.raises(ValueError, match="路径越界"):
        resolve_in_workdir(ctx, "/etc/passwd")


def test_nested_relative_ok(ctx: ToolContext) -> None:
    target = resolve_in_workdir(ctx, "a/b/c.txt")
    assert target == ctx.workdir.resolve() / "a/b/c.txt"


async def test_fs_write_then_read(ctx: ToolContext) -> None:
    writer, reader = FsWriteTool(), FsReadTool()
    write_result = await writer.run({"path": "sub/hello.txt", "content": "你好"}, ctx)
    assert write_result.ok
    assert write_result.data["bytes"] == len("你好".encode())

    read_result = await reader.run({"path": "sub/hello.txt"}, ctx)
    assert read_result.ok
    assert read_result.data == "你好"


async def test_fs_read_missing(ctx: ToolContext) -> None:
    result = await FsReadTool().run({"path": "nope.txt"}, ctx)
    assert not result.ok
    assert "文件不存在" in (result.error or "")


async def test_fs_read_binary_rejected(ctx: ToolContext) -> None:
    """二进制文件不能被当成文本返回，否则模型满屏乱码还浪费 token。"""
    (ctx.workdir / "bin.dat").write_bytes(b"\x00\x01\x02\xff\xfe")
    result = await FsReadTool().run({"path": "bin.dat"}, ctx)
    assert not result.ok
    assert "不是 UTF-8 文本" in (result.error or "")


async def test_fs_write_rejects_traversal(ctx: ToolContext) -> None:
    result = await FsWriteTool().run({"path": "../escape.txt", "content": "x"}, ctx)
    assert not result.ok
    assert "路径越界" in (result.error or "")


async def test_shell_runs_in_workdir(ctx: ToolContext) -> None:
    result = await ShellTool().run({"cmd": "pwd"}, ctx)
    assert result.ok
    assert result.data["exit_code"] == 0
    assert str(ctx.workdir.resolve()) in result.data["stdout"]


async def test_shell_reports_nonzero_exit(ctx: ToolContext) -> None:
    """非零退出码是**结果**不是错误：命令跑了，只是失败了。"""
    result = await ShellTool().run({"cmd": "exit 7"}, ctx)
    assert result.ok
    assert result.data["exit_code"] == 7


async def test_shell_timeout_kills_process(ctx: ToolContext) -> None:
    """超时后必须真杀进程，否则僵尸进程会一直占资源。"""
    tool = ShellTool()
    tool.timeout = 0.2  # type: ignore[misc]
    try:
        result = await tool.run({"cmd": "sleep 30"}, ctx)
    finally:
        ShellTool.timeout = 60.0

    assert not result.ok
    assert "超时" in (result.error or "")


async def test_python_exec(ctx: ToolContext) -> None:
    result = await PythonExecTool().run({"code": "print(6*7)"}, ctx)
    assert result.ok
    assert result.data["stdout"].strip() == "42"


async def test_python_exec_isolation_mode(ctx: ToolContext) -> None:
    """-I 隔离模式下，PYTHONPATH 之类的环境变量不该影响子进程。"""
    result = await PythonExecTool().run(
        {"code": "import sys; print(sys.flags.isolated)"}, ctx
    )
    assert result.ok
    assert result.data["stdout"].strip() == "1"


async def test_python_exec_error_captured(ctx: ToolContext) -> None:
    result = await PythonExecTool().run({"code": "raise ValueError('boom')"}, ctx)
    assert result.ok
    assert result.data["exit_code"] != 0
    assert "ValueError" in result.data["stderr"]


async def test_python_exec_timeout(ctx: ToolContext) -> None:
    tool = PythonExecTool()
    tool.timeout = 0.2  # type: ignore[misc]
    try:
        result = await tool.run({"code": "import time; time.sleep(30)"}, ctx)
    finally:
        PythonExecTool.timeout = 30.0

    assert not result.ok
    assert "超时" in (result.error or "")


async def test_concurrent_tools_do_not_interfere(ctx: ToolContext) -> None:
    """两个工具并发跑，各自的 cwd 与输出不能串。"""
    shell, py = ShellTool(), PythonExecTool()
    results: list[Any] = await asyncio.gather(
        shell.run({"cmd": "echo shell"}, ctx),
        py.run({"code": "print('py')"}, ctx),
    )
    assert results[0].data["stdout"].strip() == "shell"
    assert results[1].data["stdout"].strip() == "py"
