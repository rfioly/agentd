"""文件写入工具。"""

from __future__ import annotations

from typing import Any, ClassVar

from .base import ToolContext, ToolResult, resolve_in_workdir

MAX_BYTES = 1024 * 1024
"""单次写入上限。防止模型一次写一个 500 MB 的文件把磁盘打满。"""


class FsWriteTool:
    """写文本文件，父目录自动创建。"""

    name: ClassVar[str] = "fs_write"
    description: ClassVar[str] = "在 workdir 内写文本文件（覆盖）。父目录不存在会自动创建。"
    timeout: ClassVar[float] = 10.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对 workdir 的文件路径"},
            "content": {"type": "string", "description": "要写入的完整文本内容"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            target = resolve_in_workdir(ctx, args["path"])
        except ValueError as exc:
            return ToolResult.failure(str(exc))

        content: str = args["content"]
        encoded = content.encode("utf-8")
        if len(encoded) > MAX_BYTES:
            return ToolResult.failure(
                f"内容过大：{len(encoded)} 字节，上限 {MAX_BYTES} 字节"
            )

        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(encoded)
        except OSError as exc:
            return ToolResult.failure(f"写入失败：{exc}")

        return ToolResult.success({"path": args["path"], "bytes": len(encoded)})
