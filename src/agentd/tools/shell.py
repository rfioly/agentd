"""Shell 命令工具。

这是整个工具集里最危险的一个。阶段 4 会把它整体搬进 Docker 容器；在那之前，
它只在本机跑，所以额外加了三道闸：工作目录锁定、超时、输出截断。

不做命令白名单：白名单永远可以被绕（`python -c`、`bash -c`、`env` 都能
执行任意代码），做成白名单只会给人「已经安全了」的错觉。真正的隔离靠容器。

**超时必须杀进程组，不能只 kill 直接子进程。** `bash -c "a && b"` 会 fork 出
子进程，只杀 bash 的话，`sleep 30` 这类子进程会活下来继续占着管道写端，
`proc.wait()` 于是要等到子进程自己结束——实测 `timeout=0.3` 的命令会卡满
5 秒（等于 sleep 的时长）。用 `start_new_session=True` 让子进程独占一个进程
组，再 `killpg` 整组，才是真正的「杀掉这条命令」。
"""

from __future__ import annotations

import asyncio
import os
import signal
from typing import Any, ClassVar

from .base import ToolContext, ToolResult, resolve_in_workdir

MAX_OUTPUT = 64 * 1024
"""stdout + stderr 各自保留的字节数。"""


class ShellTool:
    """在 workdir 里跑一条 shell 命令。"""

    name: ClassVar[str] = "shell"
    description: ClassVar[str] = (
        "在 workdir 内执行 shell 命令并返回 stdout/stderr 与退出码。"
        "命令不支持交互式输入。"
    )
    timeout: ClassVar[float] = 60.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "description": "要执行的命令，交给 /bin/bash -c"},
            "cwd": {
                "type": "string",
                "description": "相对 workdir 的工作目录，省略则用 workdir 本身",
            },
        },
        "required": ["cmd"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        cmd: str = args["cmd"]
        cwd_arg: str | None = args.get("cwd")

        try:
            workdir = (
                resolve_in_workdir(ctx, cwd_arg) if cwd_arg else ctx.workdir.resolve()
            )
        except ValueError as exc:
            return ToolResult.failure(str(exc))

        if not workdir.is_dir():
            return ToolResult.failure(f"工作目录不存在：{cwd_arg}")

        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                cwd=str(workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return ToolResult.failure(f"启动进程失败：{exc}")

        try:
            async with asyncio.timeout(self.timeout):
                stdout_b, stderr_b = await proc.communicate()
        except TimeoutError:
            self._kill_group(proc)
            await proc.wait()
            return ToolResult.failure(f"命令超时（{self.timeout}s）：{cmd}")

        stdout = self._decode(stdout_b)
        stderr = self._decode(stderr_b)
        return ToolResult.success(
            {
                "exit_code": proc.returncode,
                "stdout": stdout,
                "stderr": stderr,
            }
        )

    @staticmethod
    def _kill_group(proc: asyncio.subprocess.Process) -> None:
        """杀掉整个进程组。进程已经退出时 killpg 会抛 ProcessLookupError。"""
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # 进程组已经没了，退化成单进程 kill
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    @staticmethod
    def _decode(raw: bytes) -> str:
        if len(raw) > MAX_OUTPUT:
            head = raw[:MAX_OUTPUT].decode("utf-8", errors="replace")
            return f"{head}\n…（输出超过 {MAX_OUTPUT} 字节，已截断）"
        return raw.decode("utf-8", errors="replace")
