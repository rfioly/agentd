"""Worker workspace provisioning and failure modes."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agentd.sandbox.quota import QuotaUnavailable, WorkspaceQuota, WorkspaceQuotaManager
from agentd.worker.workspaces import task_workspace


def failing_manager() -> AsyncMock:
    manager = AsyncMock(spec=WorkspaceQuotaManager)
    manager.create.side_effect = QuotaUnavailable("quota mount unavailable")
    return manager


async def test_development_workspace_falls_back_and_removes_its_directory() -> None:
    manager = failing_manager()
    async with task_workspace(uuid4(), datetime.now(UTC), manager, required=False) as workspace:
        assert workspace.project_id == 0
        assert workspace.root.is_dir()
        path = workspace.root
    assert not path.exists()


async def test_required_workspace_quota_refuses_fallback() -> None:
    manager = failing_manager()
    with pytest.raises(QuotaUnavailable, match="quota mount unavailable"):
        async with task_workspace(uuid4(), datetime.now(UTC), manager, required=True):
            pytest.fail("a required quota must not fall back")


async def test_hard_workspace_allocation_is_released_on_exit(tmp_path: Path) -> None:
    identifier = uuid4()
    started = datetime.now(UTC)
    manager = AsyncMock(spec=WorkspaceQuotaManager)
    manager.create.return_value = WorkspaceQuota(tmp_path, 42)
    async with task_workspace(identifier, started, manager, required=True) as workspace:
        assert workspace.project_id == 42 and workspace.root == tmp_path
    args, kwargs = manager.create.await_args
    assert kwargs == {"task_id": identifier, "started_at": started}
    manager.release.assert_awaited_once_with(args[0])
