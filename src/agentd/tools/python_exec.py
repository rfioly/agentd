"""Python 代码执行工具。

跑在子进程里而不是 exec()：exec 与主进程共享内存和 import 状态，模型写一段
`import sys; sys.exit()` 就能把服务干掉。子进程至少有进程边界，超时能 kill。

超时同样要杀**进程组**（理由见 `shell.py` 顶部注释）：模型写的代码可能自己
再 fork 子进程，只杀解释器本体杀不干净。

阶段 4 会把它整体搬进容器；那时这里的 cwd 限制就变成容器内路径。
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from typing import Any, ClassVar

from .base import ToolContext, ToolResult

MAX_OUTPUT = 32 * 1024


class PythonExecTool:
    """在 workdir 里执行一段 Python 代码。"""

    name: ClassVar[str] = "python_exec"
    description: ClassVar[str] = (
        "在 workdir 内以子进程执行一段 Python 代码，返回 stdout/stderr 与退出码。"
    )
    timeout: ClassVar[float] = 30.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "code": {"type": "string", "description": "要执行的 Python 源码"},
        },
        "required": ["code"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        code: str = args["code"]
        workdir = ctx.workdir.resolve()
        if not workdir.is_dir():
            return ToolResult.failure(f"workdir 不存在：{workdir}")

        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",  # 隔离模式：忽略 PYTHON* 环境变量与用户 site-packages
                "-c",
                code,
                cwd=str(workdir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            return ToolResult.failure(f"启动解释器失败：{exc}")

        try:
            async with asyncio.timeout(self.timeout):
                stdout_b, stderr_b = await proc.communicate()
        except TimeoutError:
            self._kill_group(proc)
            await proc.wait()
            return ToolResult.failure(f"执行超时（{self.timeout}s）")

        return ToolResult.success(
            {
                "exit_code": proc.returncode,
                "stdout": self._decode(stdout_b),
                "stderr": self._decode(stderr_b),
            }
        )

    @staticmethod
    def _kill_group(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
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
