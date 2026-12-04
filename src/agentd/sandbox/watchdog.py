"""Bounded sampling of a sandbox bind mount while a Docker command is running."""

import subprocess
from pathlib import Path
from time import monotonic

from ..core.logging import get_logger

log = get_logger(__name__)


def workspace_usage(path: Path) -> int:
    result = subprocess.run(
        ["/usr/bin/du", "-sb", "--", str(path)],
        capture_output=True,
        check=True,
        timeout=2,
    )
    return int(result.stdout.split(maxsplit=1)[0])


class DiskWatchdog:
    def __init__(self, workdir: Path, disk_mb: int, *, multiplier: float = 1.2) -> None:
        self._path = workdir
        self._limit = disk_mb * 1024 * 1024 * multiplier
        self._next_sample = 0.0
        self.usage_bytes = 0
        self.exceeded = False

    def sample(self, *, final: bool = False) -> None:
        now = monotonic()
        if not final and now < self._next_sample:
            return
        self._next_sample = now + 1
        try:
            self.usage_bytes = workspace_usage(self._path)
        except (OSError, subprocess.SubprocessError, ValueError, IndexError):
            log.warning("workspace_usage_unavailable", exc_info=True)
            return
        if self.usage_bytes > self._limit and not self.exceeded:
            self.exceeded = True
            log.warning(
                "workspace_watchdog_exceeded", usage_bytes=self.usage_bytes, limit=self._limit
            )
