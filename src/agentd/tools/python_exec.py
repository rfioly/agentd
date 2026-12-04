"""Run Python code in a Docker sandbox using isolated interpreter mode."""

from typing import Any, ClassVar

from .base import ToolContext, ToolResult
from .sandboxed import SandboxedTool


class PythonExecTool(SandboxedTool):
    name: ClassVar[str] = "python_exec"
    description: ClassVar[str] = (
        "在 Docker 沙箱内以 Python 隔离模式执行代码，返回 stdout、stderr 与退出码。"
    )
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
        if not ctx.workdir.is_dir():
            return ToolResult.failure(f"workdir 不存在：{ctx.workdir}")
        return await self._run_sandbox(["python", "-I", "-c", code], ctx)
