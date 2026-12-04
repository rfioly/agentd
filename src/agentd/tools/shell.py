"""Run shell commands in a Docker sandbox."""

from typing import Any, ClassVar

from .base import ToolContext, ToolResult, resolve_in_workdir
from .sandboxed import SandboxedTool


class ShellTool(SandboxedTool):
    name: ClassVar[str] = "shell"
    description: ClassVar[str] = (
        "在 Docker 沙箱的工作目录内执行 shell 命令，返回 stdout、stderr 与退出码。"
    )
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "cmd": {"type": "string", "description": "要执行的命令，交给 sh -c"},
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
            cwd = resolve_in_workdir(ctx, cwd_arg or ".")
        except ValueError as exc:
            return ToolResult.failure(str(exc))
        if not cwd.is_dir():
            return ToolResult.failure(f"工作目录不存在：{cwd_arg or ctx.workdir}")
        return await self._run_sandbox(
            cmd, ctx, cwd=cwd.relative_to(ctx.workdir.resolve()).as_posix()
        )
