"""Exercise the load-test CLI against ordinary HTTP responses."""

import json
from pathlib import Path
from runpy import run_path

import httpx
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/loadtest.py"


@pytest.mark.parametrize(
    ("submit_codes", "task_status", "expected_exit", "failed"),
    [
        ([202], "succeeded", 0, 0),
        ([202], "failed", 1, 1),
        ([429], "pending", 1, 1),
        ([202], "running", 1, 1),
        ([202, 429], "succeeded", 1, 0),
    ],
)
async def test_e2e_cli_reports_outcomes(
    monkeypatch, capsys, submit_codes, task_status, expected_exit, failed
) -> None:
    codes = iter(submit_codes)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(next(codes), json={"id": "sample-task"})
        return httpx.Response(200, json={"status": task_status})

    http_client = httpx.AsyncClient

    def create_client(**kwargs):
        return http_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", create_client)
    namespace = run_path(str(SCRIPT))
    result = await namespace["main"](
        [
            "--api-key",
            "local-test",
            "--mode",
            "e2e",
            "--count",
            str(len(submit_codes)),
            "--deadline",
            "0.02",
            "--poll-interval",
            "0",
            "--poll-jitter",
            "0",
        ],
    )
    assert result == expected_exit
    report = json.loads(capsys.readouterr().out)
    assert report["failed"] == failed
    assert report["rejected_429"] == submit_codes.count(429)
