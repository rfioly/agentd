"""Integration checks for kernel-enforced ext4 project workspaces."""

import asyncio
import errno
import os
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import docker
import pytest
import pytest_asyncio
from docker.errors import DockerException
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agentd.config import Settings
from agentd.sandbox import DockerSandbox, SandboxLimits
from agentd.sandbox.quota import QuotaUnavailable, WorkspaceAllocation, WorkspaceQuotaManager

_ROOT = Path("/var/lib/agentd/workspaces")
_MIB = 1024 * 1024


def _project_report() -> str:
    return subprocess.check_output(
        ["/usr/bin/sudo", "-n", "/usr/sbin/repquota", "-nP", str(_ROOT)],
        text=True,
        timeout=5,
    )


@pytest_asyncio.fixture
async def real_sessions() -> async_sessionmaker[AsyncSession]:
    try:
        await asyncio.to_thread(_project_report)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("ext4 prjquota mount and noninteractive quota utilities required")
    settings = Settings()
    if not settings.database_url.startswith("postgresql+asyncpg:"):
        pytest.skip("PostgreSQL is required for the persistent project sequence")
    engine = create_async_engine(settings.database_url)
    try:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except (OSError, SQLAlchemyError):
            pytest.skip("PostgreSQL is unavailable")
        async with engine.connect() as conn:
            present = await conn.scalar(
                text("SELECT to_regclass('workspace_allocations') IS NOT NULL")
            )
        assert present, "Run alembic upgrade head before ext4 integration tests"
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def docker_sandbox() -> DockerSandbox:
    try:
        with closing(docker.from_env(timeout=3)) as client:
            client.ping()
            client.images.get(DockerSandbox.IMAGE)
    except DockerException:
        pytest.skip("Docker and the locally built sandbox image are required")
    return DockerSandbox(worker_id="workspace-quota-tests")


def _write_blocks(path: Path, mib: int) -> None:
    with path.open("wb") as file:
        block = b"x" * _MIB
        for _ in range(mib):
            file.write(block)
        file.flush()
        os.fsync(file.fileno())


def _available_bytes() -> int:
    usage = os.statvfs(_ROOT)
    return usage.f_frsize * usage.f_bavail


async def test_quota_blocks_total(real_sessions, docker_sandbox) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=32, sessionmaker=real_sessions)
    key = uuid4().hex
    quota = await manager.create(key)
    try:
        result = await docker_sandbox.run(
            "dd if=/dev/zero of=first bs=1M count=17 status=none && "
            "dd if=/dev/zero of=second bs=1M count=17 status=none",
            quota.root,
            SandboxLimits(disk_mb=32),
            task_id=key,
            trace_id="kernel-project-quota",
            workspace_quota=quota,
        )
        assert result.exit_code != 0 and result.quota_enforced and result.quota_exceeded
        assert "Disk quota exceeded" in result.stderr or "No space left on device" in result.stderr
        assert 30 * _MIB <= await asyncio.to_thread(manager.usage_bytes, key) <= 33 * _MIB
        assert (quota.root / "first").stat().st_size == 17 * _MIB
    finally:
        await manager.release(key)


async def test_two_tasks_independent(real_sessions) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=16, sessionmaker=real_sessions)
    keys = [uuid4().hex for _ in range(2)]
    first = await manager.create(keys[0])
    try:
        second = await manager.create(keys[1])
        try:
            assert first.project_id != second.project_id
            for quota in (first, second):
                await asyncio.to_thread(_write_blocks, quota.root / "a", 9)
                with pytest.raises(OSError) as denied:
                    await asyncio.to_thread(_write_blocks, quota.root / "b", 9)
                assert denied.value.errno in {errno.EDQUOT, errno.ENOSPC}
            report = await asyncio.to_thread(_project_report)
            assert f"#{first.project_id} " in report and f"#{second.project_id} " in report
        finally:
            await manager.release(keys[1])
    finally:
        await manager.release(keys[0])


async def test_inode_limit(real_sessions, docker_sandbox) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=8, inode_limit=64, sessionmaker=real_sessions)
    key = uuid4().hex
    quota = await manager.create(key)
    try:
        result = await docker_sandbox.run(
            'for i in $(seq 1 80); do touch "file$i" || exit $?; done',
            quota.root,
            SandboxLimits(disk_mb=8),
            task_id=key,
            trace_id="kernel-inode-quota",
            workspace_quota=quota,
        )
        assert result.exit_code != 0 and result.quota_enforced and result.quota_exceeded
        assert 60 <= len(list(quota.root.glob("file*"))) < 64
    finally:
        await manager.release(key)


async def test_release_frees_space(real_sessions, tmp_path) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=16, sessionmaker=real_sessions)
    key = uuid4().hex
    quota = await manager.create(key)
    available_before = await asyncio.to_thread(_available_bytes)
    try:
        locked = quota.root / "locked"
        locked.mkdir()
        await asyncio.to_thread(_write_blocks, locked / "data", 8)
        locked.chmod(0)
        outside = tmp_path / "untouched"
        outside.write_text("outside")
        (quota.root / "outside").symlink_to(outside)
        allocated_available = await asyncio.to_thread(_available_bytes)
        assert available_before - allocated_available >= 8 * _MIB
    finally:
        await manager.release(key)
    await manager.release(key)
    assert not quota.root.exists()
    assert outside.read_text() == "outside"
    assert await asyncio.to_thread(_available_bytes) >= available_before - _MIB
    assert f"#{quota.project_id} " not in await asyncio.to_thread(_project_report)
    async with real_sessions() as db:
        assert await db.get(WorkspaceAllocation, key) is None


async def test_project_id_reuse_does_not_inherit(real_sessions) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=4, sessionmaker=real_sessions)
    previous = uuid4().hex
    quota = await manager.create(previous)
    await manager.release(previous)
    assert f"#{quota.project_id} " not in await asyncio.to_thread(_project_report)
    # Emulate an operator applying an old project ID to an otherwise fresh directory.
    # Normal allocation uses a non-cycling sequence and never reuses it.
    other = uuid4().hex
    directory = _ROOT / other
    directory.mkdir(mode=0o700)
    async with real_sessions.begin() as db:
        db.add(WorkspaceAllocation(workspace_key=other, project_id=quota.project_id))
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["/usr/bin/sudo", "-n", "/usr/bin/chattr", "-p", str(quota.project_id), str(directory)],
            check=True,
            timeout=5,
        )
        await asyncio.to_thread(
            subprocess.run,
            ["/usr/bin/sudo", "-n", "/usr/bin/chattr", "+P", str(directory)],
            check=True,
            timeout=5,
        )
        await asyncio.to_thread(_write_blocks, directory / "4m-plus", 5)
        assert (directory / "4m-plus").stat().st_size == 5 * _MIB
    finally:
        await manager.release(other)


async def test_abandoned_key_keeps_durable_owner(real_sessions) -> None:
    manager = WorkspaceQuotaManager(_ROOT, block_mb=4, sessionmaker=real_sessions)
    owned, unowned = uuid4().hex, uuid4().hex
    missing_owner = uuid4()
    started_at = datetime.now(UTC) - timedelta(minutes=5)
    workspace = await manager.create(owned, task_id=missing_owner, started_at=started_at)
    try:
        await manager.create(unowned)
        try:
            now = datetime.now(UTC)
            assert owned not in await manager.abandoned_keys(cutoff=started_at)
            keys = await manager.abandoned_keys(cutoff=now)
            assert owned in keys and unowned not in keys
            async with real_sessions() as db:
                entry = await db.scalar(
                    select(WorkspaceAllocation).where(WorkspaceAllocation.workspace_key == owned)
                )
                assert entry is not None and entry.project_id == workspace.project_id
                assert entry.owner_task_id == missing_owner and entry.owner_started_at == started_at
        finally:
            await manager.release(unowned)
    finally:
        await manager.release(owned)


async def test_invalid_key_and_missing_mount_are_safe(tmp_path) -> None:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        manager = WorkspaceQuotaManager(
            tmp_path, block_mb=4, sessionmaker=async_sessionmaker(engine)
        )
        with pytest.raises(ValueError, match="Invalid workspace key"):
            await manager.create("../outside")
        with pytest.raises(QuotaUnavailable):
            await manager.create("valid-short-key")
        assert not list(tmp_path.iterdir())
    finally:
        await engine.dispose()


async def test_fsize_ulimit_is_bytes(docker_sandbox, tmp_path) -> None:
    result = await docker_sandbox.run(
        [
            "python",
            "-I",
            "-c",
            "import resource; print(*resource.getrlimit(resource.RLIMIT_FSIZE))",
        ],
        tmp_path,
        SandboxLimits(disk_mb=64),
        task_id=uuid4().hex,
        trace_id="fsize-unit",
    )
    assert result.exit_code == 0 and not result.quota_enforced
    assert result.stdout.strip() == "67108864 67108864"


async def test_watchdog_kills_a_bounded_overage_without_hard_quota(
    docker_sandbox, tmp_path
) -> None:
    result = await docker_sandbox.run(
        "dd if=/dev/zero of=a bs=768K count=1 status=none && "
        "dd if=/dev/zero of=b bs=768K count=1 status=none && exec sleep 12",
        tmp_path,
        SandboxLimits(disk_mb=1, timeout_s=8),
        task_id=uuid4().hex,
        trace_id="workspace-watchdog",
    )
    assert result.exit_code == 137 and result.quota_exceeded and not result.timed_out
    assert not result.quota_enforced
    assert int(1.2 * _MIB) < result.disk_usage_bytes < 2 * _MIB
