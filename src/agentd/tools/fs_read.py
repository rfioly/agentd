"""文件读取工具。"""

from __future__ import annotations

from typing import Any, ClassVar

from .base import ToolContext, ToolResult, resolve_in_workdir

MAX_BYTES = 512 * 1024
"""单次读取上限。超过就截断并明确告诉模型被截断了。"""


class FsReadTool:
    """读文本文件。路径相对 workdir，越界直接失败。"""

    name: ClassVar[str] = "fs_read"
    description: ClassVar[str] = "读取 workdir 内的文本文件内容。路径必须相对 workdir。"
    timeout: ClassVar[float] = 10.0
    parameters: ClassVar[dict[str, Any]] = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对 workdir 的文件路径"},
        },
        "required": ["path"],
        "additionalProperties": False,
    }

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            target = resolve_in_workdir(ctx, args["path"])
        except ValueError as exc:
            return ToolResult.failure(str(exc))

        if not target.exists():
            return ToolResult.failure(f"文件不存在：{args['path']}")
        if not target.is_file():
            return ToolResult.failure(f"不是普通文件：{args['path']}")

        try:
            raw = target.read_bytes()
        except OSError as exc:
            return ToolResult.failure(f"读取失败：{exc}")

        truncated = len(raw) > MAX_BYTES
        if truncated:
            raw = raw[:MAX_BYTES]

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            # 二进制文件不该被当成文本返回：模型看到一堆乱码只会浪费 token
            return ToolResult.failure(
                f"不是 UTF-8 文本（前 4 字节 {raw[:4].hex()}），拒绝按文本返回"
            )

        if truncated:
            text += f"\n…（文件超过 {MAX_BYTES} 字节，已截断）"
        return ToolResult.success(text)
