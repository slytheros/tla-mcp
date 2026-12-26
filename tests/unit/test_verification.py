from dataclasses import replace

import pytest

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.verification import JobState, JobSupervisor, VerificationRequest
from tla_mcp.workspace import capture_workspace


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "Tiny.tla").write_text("---- MODULE Tiny ----\nX == TRUE\n====\n")
    return WorkspaceConfig(tmp_path)


def test_disabled_is_terminal(workspace):
    jobs = JobSupervisor(workspace)
    request = VerificationRequest(capture_workspace(workspace)[1].id, "sany", "Tiny.tla")
    job = jobs.submit(request)
    assert jobs.status(job) == JobState.FAILED
    result = jobs.result(job)
    assert result.outcome == "unavailable"
    assert jobs.cancel(job) == jobs.cancel(job) == JobState.FAILED
    assert jobs.result(job) == result
    with pytest.raises(ValueError, match="Unknown job"):
        jobs.status("../unknown")


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "../Tiny.tla"},
        {"target": "-help.tla"},
        {"target": "@file.tla"},
        {"configuration": "Tiny.cfg"},
        {"tool": "shell"},
        {"tool": "tlc"},
        {"workers": 2},
        {"memory_mib": 1025},
        {"timeout_seconds": 121},
        {"timeout_seconds": 0},
        {"memory_mib": True},
        {"snapshot_id": "stale"},
    ],
)
def test_rejected_before_launch(workspace, monkeypatch, changes):
    config = replace(
        workspace,
        execution_limits=ExecutionLimits(enabled=True),
        toolchain=ToolchainConfig(java=workspace.root / "Tiny.tla", tla2tools_jar=workspace.root / "Tiny.tla"),
    )
    jobs = JobSupervisor(config)
    monkeypatch.setattr(jobs, "_launch", lambda job: pytest.fail("unexpected launch"))
    request = VerificationRequest(capture_workspace(config)[1].id, "sany", "Tiny.tla")
    with pytest.raises(ValueError):
        jobs.submit(replace(request, **changes))


def test_queue_limit_and_cancel_before_claim(workspace, monkeypatch):
    config = replace(
        workspace,
        execution_limits=ExecutionLimits(enabled=True),
        toolchain=ToolchainConfig(java=workspace.root / "Tiny.tla", tla2tools_jar=workspace.root / "Tiny.tla"),
    )
    jobs = JobSupervisor(config, queue_size=1)
    monkeypatch.setattr(jobs, "_launch", lambda job: None)
    request = VerificationRequest(capture_workspace(config)[1].id, "sany", "Tiny.tla")
    first = jobs.submit(request)
    assert jobs._claim(first)
    second = jobs.submit(request)
    assert jobs.status(second) == JobState.QUEUED
    assert jobs.result(second) is None
    with pytest.raises(ValueError, match="queue is full"):
        jobs.submit(request)
    assert jobs.cancel(second) == JobState.CANCELLED
    assert not jobs._claim(second)
    assert jobs.result(second).outcome == "cancelled"
