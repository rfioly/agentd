"""Sandbox contract tests against the prebuilt Docker image."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path
from time import monotonic
from uuid import uuid4

import docker
import pytest
from docker.errors import DockerException
from requests.exceptions import RequestException

from agentd.sandbox.docker_sandbox import DockerSandbox, _truncate
from agentd.sandbox.limits import SandboxLimits


@pytest.fixture(scope="module")
def docker_client() -> Iterator[docker.DockerClient]:
    client = None
    try:
        try:
            client = docker.from_env()
            if not client.ping():
                pytest.skip("Docker daemon unavailable")
            client.images.get(DockerSandbox.IMAGE)
        except (DockerException, OSError, RequestException) as exc:
            pytest.skip(f"Docker or {DockerSandbox.IMAGE} unavailable: {exc}")
        yield client
    finally:
        if client is not None:
            client.close()


@pytest.fixture
def worker_id() -> str:
    return f"test-sandbox-{uuid4().hex}"


@pytest.fixture
def sandbox(docker_client: docker.DockerClient, worker_id: str) -> DockerSandbox:
    return DockerSandbox(docker_client, worker_id=worker_id)


async def test_normal_command(sandbox: DockerSandbox, tmp_path: Path) -> None:
    result = await sandbox.run(
        "echo hi", tmp_path, SandboxLimits(), task_id=uuid4().hex, trace_id=uuid4().hex
    )
    assert result.exit_code == 0, result.stderr
    assert result.stdout.strip() == "hi"
    assert result.timed_out is False
    assert result.oom_killed is False
    assert result.duration_ms > 0


async def test_timeout_kills_container(
    sandbox: DockerSandbox, docker_client: docker.DockerClient, tmp_path: Path
) -> None:
    task_id = uuid4().hex
    started = monotonic()
    result = await sandbox.run(
        "echo before; sleep 60",
        tmp_path,
        SandboxLimits(timeout_s=2),
        task_id=task_id,
        trace_id=uuid4().hex,
    )
    assert monotonic() - started < 10
    assert result.timed_out is True
    assert result.exit_code == 137
    assert result.stdout.strip() == "before"
    assert not await asyncio.to_thread(
        docker_client.containers.list, all=True, filters={"label": f"agentd.task_id={task_id}"}
    )


async def test_oom_killed(sandbox: DockerSandbox, tmp_path: Path) -> None:
    result = await sandbox.run(
        ["python", "-I", "-c", "data = b'x' * (160 * 1024**2)"],
        tmp_path,
        SandboxLimits(mem_mb=128),
        task_id=uuid4().hex,
        trace_id=uuid4().hex,
    )
    assert result.oom_killed is True
    assert result.timed_out is False
    assert result.exit_code == 137


PID_PROBE = """
import errno
import subprocess
from pathlib import Path

cgroup = Path("/sys/fs/cgroup")
assert cgroup.joinpath("pids.max").read_text().strip() == "32"

def max_events():
    counters = cgroup.joinpath("pids.events").read_text().splitlines()
    return int(dict(line.split() for line in counters)["max"])

before = max_events()
children = []
denied = False
try:
    for _ in range(40):
        try:
            children.append(subprocess.Popen(("/bin/sleep", "8")))
        except OSError as error:
            if error.errno != errno.EAGAIN:
                raise
            denied = True
            break
    assert denied, "the cgroup permitted every process in the finite probe"
    assert max_events() > before
finally:
    for child in children:
        child.terminate()
    for child in children:
        child.wait()
print("PID cap denied a spawn")
"""


async def test_pids_limit_enforced(sandbox: DockerSandbox, tmp_path: Path) -> None:
    limits = SandboxLimits(pids=32, timeout_s=10)
    cgroup = await sandbox.run(
        ["cat", "/sys/fs/cgroup/pids.max"],
        tmp_path,
        limits,
        task_id=uuid4().hex,
        trace_id=uuid4().hex,
    )
    assert cgroup.exit_code == 0, cgroup.stderr
    assert cgroup.stdout.strip() == "32"

    probe = await sandbox.run(
        ["python", "-I", "-c", PID_PROBE],
        tmp_path,
        limits,
        task_id=uuid4().hex,
        trace_id=uuid4().hex,
    )
    assert probe.exit_code == 0, probe.stderr
    assert probe.stdout.strip() == "PID cap denied a spawn"


async def test_readonly_root(sandbox: DockerSandbox, tmp_path: Path) -> None:
    result = await sandbox.run(
        ["touch", "/x"], tmp_path, SandboxLimits(), task_id=uuid4().hex, trace_id=uuid4().hex
    )
    assert result.exit_code != 0
    assert "Read-only file system" in result.stderr


async def test_no_container_leak(
    sandbox: DockerSandbox, docker_client: docker.DockerClient, worker_id: str, tmp_path: Path
) -> None:
    for _ in range(5):
        result = await sandbox.run(
            "echo ok", tmp_path, SandboxLimits(), task_id=uuid4().hex, trace_id=uuid4().hex
        )
        assert result.exit_code == 0, result.stderr
    assert not await asyncio.to_thread(
        docker_client.containers.list,
        all=True,
        filters={"label": ["agentd.managed=true", f"agentd.worker_id={worker_id}"]},
    )


async def test_workdir_must_match_uid(sandbox: DockerSandbox, tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir(mode=0o755)
    task_id = uuid4().hex
    trace_id = uuid4().hex
    before = await sandbox.run(
        [
            "python",
            "-I",
            "-c",
            "import os; from pathlib import Path; print(os.getuid(), os.getgid()); "
            "Path('allowed.txt').touch()",
        ],
        workdir,
        SandboxLimits(),
        task_id=task_id,
        trace_id=trace_id,
    )
    assert before.exit_code == 0, before.stderr
    assert before.stdout.strip() == f"{os.getuid()} {os.getgid()}"
    assert (workdir / "allowed.txt").is_file()

    # A normal developer cannot chown. A private directory with no write bits still
    # demonstrates that the numeric identity must obey ordinary file permissions.
    workdir.chmod(0o555)
    try:
        denied = await sandbox.run(
            ["touch", "/work/denied.txt"],
            workdir,
            SandboxLimits(),
            task_id=uuid4().hex,
            trace_id=trace_id,
        )
    finally:
        workdir.chmod(0o755)
    assert denied.exit_code != 0
    assert "Permission denied" in denied.stderr
    assert not (workdir / "denied.txt").exists()


def test_limits_nano_cpus() -> None:
    limits = SandboxLimits(cpus=0.5)
    assert int(limits.cpus * 1_000_000_000) == 500_000_000


def test_truncate_helper() -> None:
    limit = 64 * 1024
    text, truncated = _truncate(b"x" * 200_000, limit)
    assert truncated is True
    assert len(text.encode()) == limit

    text, truncated = _truncate(("中" * 50_000).encode(), limit)
    assert truncated is True
    assert text == "中" * (limit // len("中".encode()))
    assert len(text.encode()) <= limit
