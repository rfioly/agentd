"""Durable ext4 project quota allocations for task workspaces."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import stat
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import DateTime, Sequence, String, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Mapped, mapped_column

from ..core.logging import get_logger
from ..models import Base, Task, TaskStatus
from .watchdog import workspace_usage

log = get_logger(__name__)
_KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_PROJECT_IDS = Sequence(
    "workspace_project_id_seq", maxvalue=2_147_483_647, cycle=False, metadata=Base.metadata
)
_COMMAND_BUDGET_S = 5.0


class WorkspaceAllocation(Base):
    """Retain enough metadata to remove an allocation after a worker crash."""

    __tablename__ = "workspace_allocations"

    workspace_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[int] = mapped_column(unique=True)
    owner_task_id: Mapped[UUID | None]
    owner_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuotaUnavailable(RuntimeError):
    """The workspace filesystem, a quota operation, or its durable state is unavailable."""


@dataclass(frozen=True, slots=True)
class WorkspaceQuota:
    root: Path
    project_id: int


async def _run_command(*args: str) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        raise QuotaUnavailable(f"{' '.join(args)}: {exc}") from exc

    try:
        async with asyncio.timeout(_COMMAND_BUDGET_S):
            stdout, stderr = await proc.communicate()
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(TimeoutError):
            async with asyncio.timeout(1):
                await proc.communicate()
        if isinstance(exc, TimeoutError):
            raise QuotaUnavailable(f"{' '.join(args)}: timed out") from exc
        raise
    if proc.returncode:
        error = stderr.decode(errors="replace").rstrip()
        raise QuotaUnavailable(f"{' '.join(args)} exited {proc.returncode}: {error}")
    return stdout.decode(errors="replace")


async def _settle[T](task: asyncio.Task[T]) -> T:
    """Wait for a shielded cleanup operation through repeated cancellation."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise


def _restore_dir_permissions(path: Path) -> None:
    result = path.lstat()
    if stat.S_ISDIR(result.st_mode) and result.st_mode & stat.S_IRWXU != stat.S_IRWXU:
        path.chmod(stat.S_IMODE(result.st_mode) | stat.S_IRWXU, follow_symlinks=False)


def _remove_workspace(path: Path) -> None:
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except PermissionError:
        # Task-owned files can live under directories without owner permissions.
        # Restore only directory modes and never follow symlinks.
        _restore_dir_permissions(path)
        for folder, directories, _ in os.walk(path, followlinks=False):
            for directory in directories:
                _restore_dir_permissions(Path(folder) / directory)
        shutil.rmtree(path)


class WorkspaceQuotaManager:
    """Provision and clean up one hard quota for each execution's shared workdir."""

    def __init__(
        self,
        root: Path,
        *,
        block_mb: int,
        sessionmaker: async_sessionmaker[AsyncSession],
        inode_limit: int = 4096,
    ) -> None:
        if block_mb < 1 or inode_limit < 1:
            raise ValueError("Workspace block and inode limits must be positive")
        self.root = root.absolute()
        self.block_mb = block_mb
        self.inode_limit = inode_limit
        self._sessionmaker = sessionmaker

    def _workspace_path(self, workspace_key: str) -> Path:
        if _KEY.fullmatch(workspace_key) is None:
            raise ValueError("Invalid workspace key")
        return self.root / workspace_key

    async def _require_mount(self) -> None:
        if self.root.is_symlink():
            raise QuotaUnavailable(f"Refusing symlink workspace root: {self.root}")
        result = await _run_command(
            "/usr/bin/findmnt", "-nro", "FSTYPE,OPTIONS", "--mountpoint", str(self.root)
        )
        fstype, _, options = result.strip().partition(" ")
        if fstype != "ext4" or not {"rw", "prjquota"} <= set(options.split(",")):
            raise QuotaUnavailable(
                f"Workspace root is not a writable ext4 prjquota mount: {self.root}"
            )

    async def _set_quota(self, project_id: int, blocks: int, inodes: int) -> None:
        await _run_command(
            "/usr/bin/sudo",
            "-n",
            "/usr/sbin/setquota",
            "-P",
            str(project_id),
            str(blocks),
            str(blocks),
            str(inodes),
            str(inodes),
            str(self.root),
        )

    async def create(
        self,
        workspace_key: str,
        *,
        task_id: UUID | None = None,
        started_at: datetime | None = None,
    ) -> WorkspaceQuota:
        path = self._workspace_path(workspace_key)
        if (task_id is None) != (started_at is None):
            raise ValueError("Provide both the task ID and its start time, or neither")
        if started_at is not None and started_at.utcoffset() is None:
            raise ValueError("Workspace owner start time must include a timezone")

        allocation = asyncio.create_task(self._create(workspace_key, path, task_id, started_at))
        try:
            return await asyncio.shield(allocation)
        except asyncio.CancelledError:
            try:
                await _settle(allocation)
                await _settle(asyncio.create_task(self._release(workspace_key, path)))
            except QuotaUnavailable:
                log.warning(
                    "workspace_cancel_cleanup_failed", workspace_key=workspace_key, exc_info=True
                )
            raise

    async def _create(
        self, workspace_key: str, path: Path, task_id: UUID | None, started_at: datetime | None
    ) -> WorkspaceQuota:
        await self._require_mount()
        try:
            async with self._sessionmaker.begin() as db:
                project_id = await db.scalar(select(_PROJECT_IDS.next_value()))
                if project_id is None:
                    raise QuotaUnavailable(
                        "Persistent workspace project ID sequence returned no value"
                    )
                db.add(
                    WorkspaceAllocation(
                        workspace_key=workspace_key,
                        project_id=project_id,
                        owner_task_id=task_id,
                        owner_started_at=started_at,
                    )
                )
        except SQLAlchemyError as exc:
            raise QuotaUnavailable(f"Could not allocate workspace project ID: {exc}") from exc

        created = False
        try:
            await asyncio.to_thread(path.mkdir, mode=0o700)
            created = True
            await _run_command(
                "/usr/bin/sudo", "-n", "/usr/bin/chattr", "-p", str(project_id), str(path)
            )
            await _run_command("/usr/bin/sudo", "-n", "/usr/bin/chattr", "+P", str(path))
            await self._set_quota(project_id, self.block_mb * 1024, self.inode_limit)
        except (QuotaUnavailable, OSError) as exc:
            try:
                if created:
                    await self._release(workspace_key, path)
                else:
                    # A pre-existing directory was never mine to delete.
                    async with self._sessionmaker.begin() as db:
                        record = await db.get(
                            WorkspaceAllocation, workspace_key, with_for_update=True
                        )
                        if record is not None and record.project_id == project_id:
                            await db.delete(record)
            except (QuotaUnavailable, SQLAlchemyError):
                log.warning(
                    "workspace_provision_cleanup_failed", workspace_key=workspace_key, exc_info=True
                )
            if isinstance(exc, QuotaUnavailable):
                raise
            raise QuotaUnavailable(f"Could not create workspace {path}: {exc}") from exc
        return WorkspaceQuota(root=path, project_id=project_id)

    async def release(self, workspace_key: str) -> None:
        path = self._workspace_path(workspace_key)
        cleanup = asyncio.create_task(self._release(workspace_key, path))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            try:
                await _settle(cleanup)
            except QuotaUnavailable:
                log.warning(
                    "workspace_cancel_cleanup_failed", workspace_key=workspace_key, exc_info=True
                )
            raise

    async def _release(self, workspace_key: str, path: Path) -> None:
        try:
            async with self._sessionmaker.begin() as db:
                record = await db.get(WorkspaceAllocation, workspace_key, with_for_update=True)
                if record is None:
                    return
                await self._require_mount()
                await asyncio.to_thread(_remove_workspace, path)
                await self._set_quota(record.project_id, 0, 0)
                await db.delete(record)
        except (SQLAlchemyError, OSError) as exc:
            raise QuotaUnavailable(f"Could not release workspace {path}: {exc}") from exc

    async def abandoned_keys(self, *, cutoff: datetime) -> list[str]:
        """Find owned allocations superseded by task recovery, retry, or completion."""
        query = (
            select(WorkspaceAllocation.workspace_key)
            .outerjoin(Task, WorkspaceAllocation.owner_task_id == Task.id)
            .where(
                WorkspaceAllocation.owner_task_id.is_not(None),
                WorkspaceAllocation.created_at < cutoff,
                or_(
                    Task.id.is_(None),
                    Task.status != TaskStatus.RUNNING,
                    Task.started_at.is_distinct_from(WorkspaceAllocation.owner_started_at),
                ),
            )
        )
        try:
            async with self._sessionmaker() as db:
                return list(await db.scalars(query))
        except SQLAlchemyError as exc:
            raise QuotaUnavailable(f"Could not find abandoned workspaces: {exc}") from exc

    def usage_bytes(self, workspace_key: str) -> int:
        path = self._workspace_path(workspace_key)
        try:
            return workspace_usage(path)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
            raise QuotaUnavailable(f"Could not sample workspace {path}: {exc}") from exc
