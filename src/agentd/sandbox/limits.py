"""Resource limits shared by the Docker sandbox and command tools."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SandboxLimits:
    mem_mb: int = 256
    cpus: float = 0.5
    pids: int = 64
    timeout_s: float = 30.0
    # The /tmp tmpfs has a size limit. The /work bind mount uses host disk.
    disk_mb: int = 64
    allow_network: bool = False
