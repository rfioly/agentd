"""Common command-tool adapter for the Docker sandbox."""

from collections.abc import Sequence
from dataclasses import asdict
from os import getpid
from socket import gethostname
from typing import ClassVar

from ..sandbox.docker_sandbox import DockerSandbox, SandboxUnavailable
from ..sandbox.limits import SandboxLimits
from ..sandbox.quota import WorkspaceQuota
from .base import ToolContext, ToolResult


def create_worker_sandbox() -> DockerSandbox:
    return DockerSandbox(worker_id=f"{gethostname()}:{getpid()}")


class SandboxedTool:
    timeout: ClassVar[float] = SandboxLimits().timeout_s
    manages_timeout: ClassVar[bool] = True

    def __init__(self, sandbox: DockerSandbox | None = None) -> None:
        self._sandbox = sandbox if sandbox is not None else create_worker_sandbox()

    async def _run_sandbox(
        self, command: str | Sequence[str], ctx: ToolContext, *, cwd: str | None = None
    ) -> ToolResult:
        disk_mb: int = ctx.extra.get("workspace_disk_mb", SandboxLimits().disk_mb)
        quota: WorkspaceQuota | None = ctx.extra.get("workspace_quota")
        limits = SandboxLimits(timeout_s=self.timeout, disk_mb=disk_mb)
        try:
            result = await self._sandbox.run(
                command,
                ctx.workdir,
                limits,
                task_id=ctx.task_id,
                trace_id=ctx.trace_id,
                cwd=cwd,
                workspace_quota=quota,
            )
        except SandboxUnavailable as exc:
            return ToolResult.failure(f"沙箱不可用：{exc}")

        error = None
        if result.quota_exceeded:
            error = f"工作目录超出配额（{limits.disk_mb}MB），已中止"
        elif result.timed_out:
            error = f"命令超时（{limits.timeout_s:g}s）已终止"
        elif result.oom_killed:
            error = f"内存超限（{limits.mem_mb}MB）被 OOM kill"
        elif result.exit_code != 0:
            first_line = result.stderr.partition("\n")[0].strip()
            error = first_line or f"命令退出码 {result.exit_code}"
        return ToolResult(
            ok=result.exit_code == 0 and not (result.timed_out or result.quota_exceeded),
            data=asdict(result),
            error=error,
        )
