"""The worker concurrency knob must actually reach ARQ.

ARQ defaults ``max_jobs`` to 10. Without wiring it, end-to-end throughput
silently plateaus and the symptom ("submit is fast, completion is slow") looks
like a database problem. These tests exist so the wiring cannot be dropped again.

Two facts make the tests look unusual:

* ``WorkerSettings.max_jobs`` is a class attribute read at import time — ARQ
  only ever looks there — so the env-var case has to reload the module.
* The repo's own ``.env`` sets ``WORKER_MAX_JOBS`` for local runs. Tests build
  ``Settings`` with ``_env_file=None`` so a developer's local override cannot
  turn a green suite red.
"""

from __future__ import annotations

import importlib

import pytest

from agentd.config import Settings, get_settings


def test_max_jobs_defaults_to_ten() -> None:
    assert Settings(_env_file=None).worker_max_jobs == 10


def test_max_jobs_reads_the_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MAX_JOBS", "23")
    assert Settings(_env_file=None).worker_max_jobs == 23


def test_max_jobs_rejects_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MAX_JOBS", "0")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_worker_settings_carries_the_configured_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_MAX_JOBS", "23")
    get_settings.cache_clear()
    import agentd.worker.settings as module

    reloaded = importlib.reload(module)
    try:
        assert reloaded.WorkerSettings.max_jobs == get_settings().worker_max_jobs
    finally:
        monkeypatch.delenv("WORKER_MAX_JOBS", raising=False)
        get_settings.cache_clear()
        importlib.reload(module)
