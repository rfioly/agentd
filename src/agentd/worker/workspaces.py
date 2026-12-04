"""Keep each execution's workspace bound to its own durable allocation."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from ..core.logging import get_logger
from ..queue import JOB_TIMEOUT
from ..sandbox.docker_sandbox import DockerSandbox, SandboxUnavailable
from ..sandbox.quota import QuotaUnavailable, WorkspaceQuota, WorkspaceQuotaManager

log = get_logger(__name__)
_ABANDONED_AFTER = timedelta(seconds=JOB_TIMEOUT + 30)


@asynccontextmanager
async def task_workspace(
    task_id: UUID,
    started_at: datetime | None,
    manager: WorkspaceQuotaManager | None,
    *,
    required: bool,
    sandbox: DockerSandbox | None = None,
) -> AsyncIterator[WorkspaceQuota]:
    if manager is None:
        if required:
            raise QuotaUnavailable("No workspace quota manager is configured")
    else:
        if started_at is None:
            raise ValueError("A claimed task must have a start timestamp")
        key = uuid4().hex
        try:
            workspace = await manager.create(key, task_id=task_id, started_at=started_at)
        except QuotaUnavailable:
            if required:
                raise
            log.warning("workspace_quota_fallback", task_id=str(task_id), exc_info=True)
        else:
            try:
                yield workspace
            finally:
                await _release_workspace(manager, key, workspace.root, sandbox)
            return

    with TemporaryDirectory(prefix="agentd-") as temporary:
        yield WorkspaceQuota(Path(temporary), 0)


async def _release_workspace(
    manager: WorkspaceQuotaManager, key: str, workdir: Path, sandbox: DockerSandbox | None
) -> None:
    try:
        if sandbox is not None and workdir in await asyncio.to_thread(sandbox.mounted_workspaces):
            log.warning("workspace_still_mounted", workspace_key=key)
            return
        await manager.release(key)
    except (QuotaUnavailable, SandboxUnavailable):
        log.warning("workspace_release_deferred", workspace_key=key, exc_info=True)


async def reap_abandoned_workspaces(manager: WorkspaceQuotaManager, sandbox: DockerSandbox) -> None:
    cutoff = datetime.now(UTC) - _ABANDONED_AFTER
    try:
        keys = await manager.abandoned_keys(cutoff=cutoff)
        if not keys:
            return
        await asyncio.to_thread(sandbox.cleanup_orphans)
        mounts = await asyncio.to_thread(sandbox.mounted_workspaces)
    except (QuotaUnavailable, SandboxUnavailable):
        log.warning("workspace_reaper_unavailable", exc_info=True)
        return
    for key in keys:
        target = manager.root / key
        if target not in mounts:
            await _release_workspace(manager, key, target, None)
