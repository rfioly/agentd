"""Run one command per disposable Docker container."""

from __future__ import annotations

import asyncio
import os
import re
from codecs import getincrementaldecoder
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path, PurePosixPath
from threading import Event
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import docker
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.models.containers import Container
from docker.types import LogConfig, Mount, Ulimit
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout, RequestException
from urllib3.exceptions import ReadTimeoutError

from ..core.logging import get_logger
from ..core.metrics import sandbox_starts_total
from .limits import SandboxLimits
from .watchdog import DiskWatchdog

if TYPE_CHECKING:
    from .quota import WorkspaceQuota

log = get_logger(__name__)

_WAIT_SLICE_S = 0.5
_DOCKER_REQUEST_S = 5.0
_ORPHAN_AGE_S = 300.0
_ORPHAN_GRACE_S = 30.0
_QUOTA_ERROR = re.compile(
    "Disk quota exceeded|No space left on device|File too large", re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class SandboxResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    truncated: bool
    oom_killed: bool
    timed_out: bool = False
    disk_usage_bytes: int = 0
    quota_exceeded: bool = False
    quota_enforced: bool = False


class SandboxUnavailable(RuntimeError):
    """Docker or the sandbox image is unavailable."""


class _RunCancelled(Exception):
    """The awaiting task requested synchronous container cleanup."""


def _truncate(data: bytes, limit: int) -> tuple[str, bool]:
    """Keep a UTF-8 prefix within limit bytes, including replacement characters."""
    truncated = len(data) > limit
    decoder = getincrementaldecoder("utf-8")(errors="replace")
    # PostgreSQL JSONB cannot store a NUL even when it is valid UTF-8.
    text = decoder.decode(data[:limit], final=not truncated).replace("\x00", "\u2400")
    encoded = text.encode("utf-8")
    if len(encoded) > limit:
        return encoded[:limit].decode("utf-8", errors="ignore"), True
    return text, truncated


def _is_read_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (ReadTimeout, ReadTimeoutError)):
        return True
    if not isinstance(exc, RequestsConnectionError):
        return False
    # Unix-socket adapters can wrap urllib3's ReadTimeoutError in ConnectionError.
    wrapped = (*exc.args, exc.__cause__, exc.__context__)
    return any(isinstance(part, ReadTimeoutError) for part in wrapped) or (
        "read timed out" in str(exc).lower()
    )


class DockerSandbox:
    IMAGE = "agentd-sandbox:latest"
    MAX_OUTPUT = 64 * 1024
    LABEL_MANAGED = "agentd.managed"
    LABEL_TASK = "agentd.task_id"
    LABEL_TRACE = "agentd.trace_id"
    LABEL_WORKER = "agentd.worker_id"
    LABEL_TIMEOUT = "agentd.timeout_s"

    def __init__(self, client: docker.DockerClient | None = None, *, worker_id: str) -> None:
        self._client = client
        self._worker_id = worker_id

    @contextmanager
    def _connection(self) -> Iterator[docker.DockerClient]:
        if self._client is not None:
            yield self._client
            return
        client = docker.from_env(timeout=_DOCKER_REQUEST_S)
        try:
            yield client
        finally:
            client.close()

    async def run(
        self,
        cmd: str | Sequence[str],
        workdir: Path,
        limits: SandboxLimits,
        *,
        task_id: str,
        trace_id: str,
        cwd: str | None = None,
        workspace_quota: WorkspaceQuota | None = None,
    ) -> SandboxResult:
        if limits.allow_network:
            raise ValueError("Sandbox network access is disabled")
        if (
            min(limits.mem_mb, limits.pids, limits.disk_mb) <= 0
            or not isfinite(limits.cpus)
            or limits.cpus < 1e-9
            or not isfinite(limits.timeout_s)
            or limits.timeout_s <= 0
        ):
            raise ValueError("Sandbox resource limits must be finite and positive")
        cancelled = Event()
        execution = asyncio.create_task(
            asyncio.to_thread(
                self._run_sync,
                cmd,
                workdir,
                limits,
                task_id,
                trace_id,
                cwd,
                cancelled,
                workspace_quota,
            )
        )
        try:
            return await asyncio.shield(execution)
        except asyncio.CancelledError:
            cancelled.set()
            while True:
                try:
                    await asyncio.shield(execution)
                except asyncio.CancelledError:
                    if not execution.cancelled():
                        continue
                except _RunCancelled:
                    pass
                except Exception:
                    log.exception("sandbox_cancel_cleanup_failed", task_id=task_id)
                break
            raise

    def _run_sync(
        self,
        cmd: str | Sequence[str],
        workdir: Path,
        limits: SandboxLimits,
        task_id: str,
        trace_id: str,
        cwd: str | None,
        cancelled: Event,
        workspace_quota: WorkspaceQuota | None,
    ) -> SandboxResult:
        root = workdir.resolve(strict=True)
        quota_enforced = workspace_quota is not None and workspace_quota.project_id > 0
        if workspace_quota is not None and workspace_quota.root != root:
            raise ValueError("Sandbox workspace does not match its quota allocation")
        relative = Path(cwd or ".")
        target = (root / relative).resolve(strict=True)
        if relative.is_absolute() or not target.is_relative_to(root) or not target.is_dir():
            raise ValueError("Sandbox working directory must be inside workdir")
        container_cwd = str(PurePosixPath("/work", *target.relative_to(root).parts))
        command = ["sh", "-c", cmd] if isinstance(cmd, str) else list(cmd)
        labels = {
            self.LABEL_MANAGED: "true",
            self.LABEL_TASK: task_id,
            self.LABEL_TRACE: trace_id,
            self.LABEL_WORKER: self._worker_id,
            self.LABEL_TIMEOUT: str(limits.timeout_s),
        }
        connected = False
        try:
            with self._connection() as client:
                connected = True
                return self._execute(
                    client, command, root, container_cwd, limits, labels, cancelled, quota_enforced
                )
        except ImageNotFound as exc:
            raise SandboxUnavailable(f"Sandbox image {self.IMAGE} is unavailable") from exc
        except (DockerException, RequestException, ReadTimeoutError) as exc:
            if not connected:
                sandbox_starts_total.labels(outcome="failed").inc()
            raise SandboxUnavailable(f"Docker sandbox request failed: {exc}") from exc

    def _execute(
        self,
        client: docker.DockerClient,
        command: list[str],
        root: Path,
        container_cwd: str,
        limits: SandboxLimits,
        labels: dict[str, str],
        cancelled: Event,
        quota_enforced: bool,
    ) -> SandboxResult:
        if cancelled.is_set():
            raise _RunCancelled
        started = monotonic()
        name = f"agentd-{uuid4().hex}"
        watchdog = DiskWatchdog(root, limits.disk_mb)
        fsize_bytes = limits.disk_mb * 1024 * 1024
        container = None
        did_start = False
        try:
            # Keep the container handle if start fails. Unlike containers.run(),
            # create() uses the local image and does not pull when it is missing.
            container = client.containers.create(
                image=self.IMAGE,
                command=command,
                name=name,
                mem_limit=f"{limits.mem_mb}m",
                memswap_limit=f"{limits.mem_mb}m",
                nano_cpus=int(limits.cpus * 1_000_000_000),
                pids_limit=limits.pids,
                network_disabled=True,
                network_mode="none",
                read_only=True,
                tmpfs={"/tmp": f"size={limits.disk_mb}m"},
                # Explicit mounts reject a missing bind source. Per-file fsize is in bytes.
                mounts=[Mount("/work", str(root), type="bind")],
                ulimits=[Ulimit(name="fsize", soft=fsize_bytes, hard=fsize_bytes)],
                working_dir=container_cwd,
                user=f"{os.getuid()}:{os.getgid()}",
                security_opt=["no-new-privileges"],
                cap_drop=["ALL"],
                # JSON-file logging replaces Unicode split across log records.
                log_config=LogConfig(type="local"),
                labels=labels,
                detach=True,
            )
            if cancelled.is_set():
                raise _RunCancelled
            container.start()
            did_start = True
            sandbox_starts_total.labels(outcome="started").inc()
            log.info(
                "sandbox_started",
                container_id=container.id,
                task_id=labels[self.LABEL_TASK],
                trace_id=labels[self.LABEL_TRACE],
            )
            exit_code = self._wait(container, limits.timeout_s, cancelled, watchdog)
            timed_out = exit_code is None and not watchdog.exceeded
            if exit_code is None:
                try:
                    container.kill()
                except APIError as exc:
                    if exc.status_code != 409:
                        raise
            container.reload()
            state = container.attrs["State"]
            if exit_code is None:
                exit_code = int(state["ExitCode"])
            stdout, stdout_cut = self._capture(container, stdout=True)
            stderr, stderr_cut = self._capture(container, stdout=False)
            watchdog.sample(final=True)
        except (DockerException, RequestException, ReadTimeoutError) as exc:
            if not did_start:
                outcome = "unavailable" if isinstance(exc, ImageNotFound) else "failed"
                sandbox_starts_total.labels(outcome=outcome).inc()
            raise
        finally:
            with suppress(NotFound):
                if container is None:
                    # Creation can succeed in the daemon even if its response gets lost.
                    candidate = client.containers.get(name)
                    if all(candidate.labels.get(key) == value for key, value in labels.items()):
                        container = candidate
                if container is not None:
                    container.remove(force=True)

        return SandboxResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=int((monotonic() - started) * 1000),
            truncated=stdout_cut or stderr_cut,
            oom_killed=bool(state["OOMKilled"]),
            timed_out=timed_out,
            disk_usage_bytes=watchdog.usage_bytes,
            quota_exceeded=watchdog.exceeded or _QUOTA_ERROR.search(stderr) is not None,
            quota_enforced=quota_enforced,
        )

    @staticmethod
    def _wait(
        container: Container, budget: float, cancelled: Event, watchdog: DiskWatchdog
    ) -> int | None:
        # Docker's timeout is for the HTTP wait request. Poll it to let cancellation
        # clean up promptly while using one wall-clock deadline for the command.
        deadline = monotonic() + budget
        while not cancelled.is_set():
            watchdog.sample()
            if watchdog.exceeded:
                return None
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            try:
                return int(container.wait(timeout=min(remaining, _WAIT_SLICE_S))["StatusCode"])
            except (ReadTimeout, RequestsConnectionError, ReadTimeoutError) as exc:
                if not _is_read_timeout(exc):
                    raise
        raise _RunCancelled

    def _capture(self, container: Container, *, stdout: bool) -> tuple[str, bool]:
        chunks = container.logs(stdout=stdout, stderr=not stdout, stream=True, follow=False)
        captured = bytearray()
        try:
            for chunk in chunks:
                captured.extend(chunk[: self.MAX_OUTPUT + 1 - len(captured)])
                if len(captured) > self.MAX_OUTPUT:
                    break
        finally:
            chunks.close()
        return _truncate(bytes(captured), self.MAX_OUTPUT)

    def cleanup_orphans(self, *, older_than_s: float = _ORPHAN_AGE_S) -> int:
        """Remove only managed containers older than every command's time budget."""
        if not isfinite(older_than_s) or older_than_s < 0:
            raise ValueError("Sandbox orphan age must be finite and nonnegative")
        now = datetime.now(UTC)
        count = 0
        try:
            with self._connection() as client:
                containers = client.containers.list(
                    all=True, filters={"label": f"{self.LABEL_MANAGED}=true"}, ignore_removed=True
                )
                for container in containers:
                    if container.labels.get(self.LABEL_MANAGED) != "true":
                        continue
                    created = datetime.fromisoformat(container.attrs["Created"])
                    if (now - created).total_seconds() <= max(
                        older_than_s, self._orphan_min_age(container)
                    ):
                        continue
                    try:
                        container.remove(force=True)
                    except NotFound:
                        continue
                    count += 1
        except (DockerException, RequestException, ReadTimeoutError) as exc:
            raise SandboxUnavailable(f"Docker sandbox cleanup failed: {exc}") from exc
        return count

    def mounted_workspaces(self) -> set[Path]:
        """Return managed bind sources that Docker may still be using."""
        paths: set[Path] = set()
        try:
            with self._connection() as client:
                containers = client.containers.list(
                    all=True, filters={"label": f"{self.LABEL_MANAGED}=true"}, ignore_removed=True
                )
                for container in containers:
                    for mount in container.attrs.get("Mounts", []):
                        source = mount.get("Source")
                        if mount.get("Destination") == "/work" and isinstance(source, str):
                            paths.add(Path(source))
        except (DockerException, RequestException, ReadTimeoutError) as exc:
            raise SandboxUnavailable(f"Docker workspace inventory failed: {exc}") from exc
        return paths

    def _orphan_min_age(self, container: Container) -> float:
        # Legacy or incomplete managed labels use the conservative default.
        try:
            budget = float(container.labels[self.LABEL_TIMEOUT])
        except (KeyError, ValueError):
            return _ORPHAN_AGE_S
        if not isfinite(budget) or budget <= 0:
            return _ORPHAN_AGE_S
        return budget + _ORPHAN_GRACE_S
