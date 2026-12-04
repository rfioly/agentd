#!/usr/bin/env python
"""Load test for the agentd task pipeline.

Two modes, deliberately separated because they measure different code:

  submit  POST /v1/tasks only. Measures the API admission path: bearer auth,
          rate limit (Redis fixed window), daily quota (Postgres COUNT under a
          row lock), task insert, ARQ enqueue. No worker, no container.
  e2e     POST, then poll until the task reaches a terminal state. Measures the
          whole pipeline, so the number *includes* Docker container create +
          start and the LocalLLM stub. Reported separately on purpose: mixing
          the two would attribute Docker's cost to this service.

Usage:
    python scripts/loadtest.py --api-key KEY --mode submit --count 500 --concurrency 50
    python scripts/loadtest.py --api-key KEY --mode e2e --count 200 --concurrency 20

Exit code is 1 for unexpected submission failures. In e2e mode every
requested task must be accepted and observed to succeed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

TERMINAL = {"succeeded", "failed", "cancelled", "timeout"}


@dataclass
class Stats:
    """Latency samples plus outcome counters."""

    latencies: list[float] = field(default_factory=list)
    ok: int = 0
    rejected: int = 0
    failed: int = 0
    statuses: dict[int, int] = field(default_factory=dict)

    def record(self, status: int, elapsed: float) -> None:
        self.latencies.append(elapsed)
        self.statuses[status] = self.statuses.get(status, 0) + 1
        if 200 <= status < 300:
            self.ok += 1
        elif status == 429:
            self.rejected += 1
        else:
            self.failed += 1

    def percentiles(self) -> dict[str, float]:
        if not self.latencies:
            return {}
        ordered = sorted(self.latencies)
        return {
            "min": round(ordered[0], 2),
            "p50": round(_pct(ordered, 0.50), 2),
            "p95": round(_pct(ordered, 0.95), 2),
            "p99": round(_pct(ordered, 0.99), 2),
            "max": round(ordered[-1], 2),
            "mean": round(statistics.fmean(ordered), 2),
        }


def _pct(ordered: list[float], q: float) -> float:
    """Nearest-rank percentile. No numpy dependency: this must run in the venv."""
    if len(ordered) == 1:
        return ordered[0]
    idx = min(round(q * (len(ordered) - 1)), len(ordered) - 1)
    return ordered[idx]


async def submit_one(client: httpx.AsyncClient, text: str, stats: Stats) -> str | None:
    started = time.perf_counter()
    try:
        resp = await client.post("/v1/tasks", json={"input": text})
    except httpx.HTTPError:
        stats.record(0, (time.perf_counter() - started) * 1000)
        return None
    stats.record(resp.status_code, (time.perf_counter() - started) * 1000)
    return str(resp.json()["id"]) if resp.status_code == 202 else None


async def run_submit(args: argparse.Namespace) -> dict[str, Any]:
    stats = Stats()
    created: list[str] = []
    sem = asyncio.Semaphore(args.concurrency)
    limits = httpx.Limits(
        max_connections=args.concurrency,
        max_keepalive_connections=args.concurrency,
    )

    async with httpx.AsyncClient(
        base_url=args.base_url,
        headers={"Authorization": f"Bearer {args.api_key}"},
        timeout=args.http_timeout,
        limits=limits,
    ) as client:

        async def task() -> None:
            async with sem:
                task_id = await submit_one(client, args.input, stats)
                if task_id is not None:
                    created.append(task_id)

        started = time.perf_counter()
        await asyncio.gather(*(task() for _ in range(args.count)))
        wall = time.perf_counter() - started

    return {
        "mode": "submit",
        "count": args.count,
        "concurrency": args.concurrency,
        "wall_s": round(wall, 2),
        "throughput_per_s": round(args.count / wall, 1),
        "ok": stats.ok,
        "rejected_429": stats.rejected,
        "failed": stats.failed,
        "statuses": {str(k): v for k, v in sorted(stats.statuses.items())},
        "submit_latency_ms": stats.percentiles(),
        "task_ids": created[:5],
    }


async def run_e2e(args: argparse.Namespace) -> dict[str, Any]:
    submit_stats = Stats()
    sem = asyncio.Semaphore(args.concurrency)
    limits = httpx.Limits(
        max_connections=args.concurrency,
        max_keepalive_connections=args.concurrency,
    )

    async with httpx.AsyncClient(
        base_url=args.base_url,
        headers={"Authorization": f"Bearer {args.api_key}"},
        timeout=args.http_timeout,
        limits=limits,
    ) as client:
        submitted_at: dict[str, float] = {}
        t0 = time.perf_counter()

        async def task() -> None:
            async with sem:
                started = time.perf_counter()
                task_id = await submit_one(client, args.input, submit_stats)
                if task_id is not None:
                    submitted_at[task_id] = started

        await asyncio.gather(*(task() for _ in range(args.count)))
        submit_wall = time.perf_counter() - t0

        if not submitted_at:
            return {
                "mode": "e2e",
                "error": "nothing was accepted",
                "rejected_429": submit_stats.rejected,
                "failed": max(submit_stats.failed, 1),
                "statuses": {str(k): v for k, v in sorted(submit_stats.statuses.items())},
            }

        # 轮询终态。间隔带抖动，避免 N 个客户端在同一毫秒撞同一行。
        pending = set(submitted_at)
        done: dict[str, dict[str, Any]] = {}
        completed_at: dict[str, float] = {}
        try:
            async with asyncio.timeout(args.deadline):
                while pending:
                    for task_id in list(pending):
                        try:
                            resp = await client.get(f"/v1/tasks/{task_id}")
                        except httpx.HTTPError:
                            continue
                        if resp.status_code != 200:
                            continue
                        body = resp.json()
                        if body["status"] in TERMINAL:
                            done[task_id] = body
                            completed_at[task_id] = time.perf_counter()
                            pending.discard(task_id)
                    if pending:
                        await asyncio.sleep(
                            args.poll_interval + random.uniform(0, args.poll_jitter)
                        )
        except TimeoutError:
            pass

        finished = time.perf_counter()
        # 每个任务用它自己被观测到终态的那一刻，而不是整场结束的时刻 —— 后者会把
        # 尾部时长平摊给所有任务，算出虚假的几十秒。
        end_to_end = [completed_at[task_id] - submitted_at[task_id] for task_id in done]
        status_counts: dict[str, int] = {}
        for body in done.values():
            status_counts[body["status"]] = status_counts.get(body["status"], 0) + 1
        if pending:
            status_counts["unfinished"] = len(pending)

    return {
        "mode": "e2e",
        "count": args.count,
        "concurrency": args.concurrency,
        "accepted": len(submitted_at),
        "rejected_429": submit_stats.rejected,
        "submit_wall_s": round(submit_wall, 2),
        "total_wall_s": round(finished - t0, 2),
        "completed": len(done),
        "failed": submit_stats.failed + len(submitted_at) - status_counts.get("succeeded", 0),
        "unfinished": len(pending),
        "throughput_per_s": round(len(done) / (finished - t0), 2),
        "status_counts": status_counts,
        "submit_latency_ms": submit_stats.percentiles(),
        "task_latency_ms": Stats(latencies=[v * 1000 for v in end_to_end]).percentiles(),
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=os.environ.get("AGENTD_API_KEY"))
    parser.add_argument("--mode", choices=("submit", "e2e"), default="submit")
    parser.add_argument("--count", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument(
        "--input",
        default="列出当前目录的文件",
        help="必须能被 LocalLLM 识别，否则每个任务都会 failed",
    )
    parser.add_argument("--http-timeout", type=float, default=30.0)
    parser.add_argument("--deadline", type=float, default=600.0, help="e2e 等终态的总上限（秒）")
    parser.add_argument("--poll-interval", type=float, default=0.25)
    parser.add_argument("--poll-jitter", type=float, default=0.15)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    if not args.api_key:
        parser.error("provide --api-key or set AGENTD_API_KEY")
    if args.count < 1 or args.concurrency < 1 or args.deadline <= 0:
        parser.error("--count, --concurrency and --deadline must be positive")
    return args


async def main(argv: list[str]) -> int:
    args = parse_args(argv)
    result = await (run_submit(args) if args.mode == "submit" else run_e2e(args))
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        await asyncio.to_thread(Path(args.out).write_text, text + "\n", encoding="utf-8")
    rejected = args.mode == "e2e" and result.get("rejected_429", 0) > 0
    return int(result.get("failed", 0) > 0 or rejected)


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
