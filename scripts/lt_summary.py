#!/usr/bin/env python
"""Condense a loadtest JSON result into one line, for a sweep table."""

from __future__ import annotations

import json
import sys
from pathlib import Path


def summarise(path: Path, label: str) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    lat = data.get("task_latency_ms") or data.get("submit_latency_ms") or {}
    return (
        f"{label:<16} count={data.get('count'):<5} "
        f"ok={data.get('ok', data.get('completed')):<5} "
        f"429={data.get('rejected_429'):<5} "
        f"wall={data.get('total_wall_s', data.get('wall_s'))}s "
        f"thr={data.get('throughput_per_s')}/s "
        f"p50={lat.get('p50')}ms p95={lat.get('p95')}ms p99={lat.get('p99')}ms"
    )


def main(argv: list[str]) -> int:
    for arg in argv:
        label, _, raw = arg.partition("=")
        path = Path(raw or label)
        print(summarise(path, label if raw else path.stem))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
