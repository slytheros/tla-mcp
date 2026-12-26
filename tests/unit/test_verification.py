import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict, replace
from threading import Event

import pytest

from tla_mcp import cli
from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.main import WorkspaceService
from tla_mcp.mcp_server import _invoke
from tla_mcp.verification import JobState, JobSupervisor, VerificationRequest, VerificationResult
from tla_mcp.workspace import capture_workspace


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "Tiny.tla").write_text("---- MODULE Tiny ----\nX == TRUE\n====\n")
    return WorkspaceConfig(tmp_path)


def test_obligation_page_budget_and_previews(workspace, monkeypatch):
    jobs = JobSupervisor(workspace)
    job = "proof"
    base = {"id": 1, "span": {}, "status": "proved", "fingerprint": None, "text": "", "attempts": []}
    padding = 65_536 - len(json.dumps({**base, "job_id": job}))
    exact = {**base, "text": "x" * padding}
    attempts = [
        {"text": "a" * 2000, "hypotheses": None, "method": str(n), "reason": "b" * 2000}
        for n in range(10)
    ]
    oversized = {**base, "id": 2, "text": "x" * (padding + 1), "attempts": attempts}
    # JSON escapes each non-ASCII character, so even the shortened text exceeds the budget.
    unicode_record = {**base, "id": 3, "text": "😀" * 8192}
    records = [exact, oversized, unicode_record, {**base, "id": 4}]
    artifact = workspace.root / "obligations.jsonl"
    artifact.write_text("".join(json.dumps(record) + "\n" for record in records))
    evidence = {"obligation_count": len(records), "complete": True}
    result = VerificationResult(job, "snapshot", "passed", "tools", None, evidence, [])
    monkeypatch.setattr(jobs, "proof_result", lambda job_id: result)
    monkeypatch.setattr(jobs, "_artifact", lambda job_id, name: artifact)

    first = jobs.obligations(job)
    assert first.items == ({**exact, "job_id": job},)
    assert first.next_cursor
    second = jobs.obligations(job, cursor=first.next_cursor)
    preview, = second.items
    assert preview["truncated"] and preview["attempt_count"] == 10
    assert preview["text"] == "x" * 8192
    assert [attempt["method"] for attempt in preview["attempts"]] == list(map(str, range(2, 10)))
    assert preview["attempts"][0]["text"] == "a" * 1024
    assert preview["attempts"][0]["reason"] == "b" * 1024
    assert second.next_cursor
    third = jobs.obligations(job, cursor=second.next_cursor)
    assert third.items == ({
        "job_id": job, "id": 3, "span": {}, "status": "proved", "fingerprint": None,
        "attempt_count": 0, "truncated": True,
    },)
    assert third.next_cursor
    last = jobs.obligations(job, cursor=third.next_cursor)
    assert last.items == ({**records[-1], "job_id": job},)
    assert not last.next_cursor
    assert list(jobs.proof_records(result)) == records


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
    monkeypatch.setattr(jobs, "_launch", lambda job, owner: pytest.fail("unexpected launch"))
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
    monkeypatch.setattr(jobs, "_launch", lambda job, owner: None)
    monkeypatch.setattr(jobs.ledger, "_owned", lambda job: True)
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


@pytest.fixture
def running_job(workspace, monkeypatch):
    config = replace(
        workspace,
        execution_limits=ExecutionLimits(enabled=True),
        toolchain=ToolchainConfig(java=workspace.root / "Tiny.tla", tla2tools_jar=workspace.root / "Tiny.tla"),
    )
    service = WorkspaceService(config)
    jobs = service.jobs
    monkeypatch.setattr(jobs, "_launch", lambda job, owner: jobs._claim(job))
    job = jobs.submit(VerificationRequest(None, "sany", "Tiny.tla"))
    return service, job


def test_pending_cancel_is_bounded_and_visible_to_other_callers(running_job):
    service, job = running_job
    jobs = service.jobs
    started = time.monotonic()
    response = service.cancel_job(job)
    assert time.monotonic() - started < 5.5
    for page in (response, WorkspaceService(service.config).get_job_status(job)):
        assert page.completeness == "partial"
        assert page.items[0]["job_id"] == job
        assert page.items[0]["state"] == "running"
        assert page.items[0]["result"] is None
        assert {"cancellation_pending", "recovery_required"} <= {d["code"] for d in page.diagnostics}
    assert jobs._stopped(job)


def test_cancel_reports_database_failure_before_commit(running_job, monkeypatch):
    service, job = running_job
    ledger = service.jobs.ledger

    def fail_initialization(db):
        db.execute("SELECT * FROM missing_table")

    monkeypatch.setattr(ledger, "_initialized", False)
    monkeypatch.setattr(ledger, "_initialize", fail_initialization)
    with pytest.raises(OSError, match="Could not confirm cancellation") as error:
        service.cancel_job(job)
    assert not isinstance(error.value, TimeoutError)
    assert isinstance(error.value.__cause__, sqlite3.OperationalError)
    assert not WorkspaceService(service.config).jobs._stopped(job)


def test_cancel_preserves_acknowledgement_after_failed_poll(running_job, monkeypatch, capsys):
    service, job = running_job
    ledger = service.jobs.ledger

    def fail_poll(job_id, deadline):
        with ledger.connect(deadline) as db:
            db.execute("SELECT * FROM missing_table")

    monkeypatch.setattr(ledger, "status", fail_poll)
    response = _invoke(service.cancel_job, job)
    assert service.jobs._stopped(job)
    assert response.completeness == "partial"
    assert response.items[0]["state"] == "running"
    assert response.items[0]["result"] is None
    diagnostics = {d["code"]: d for d in response.diagnostics}
    assert "cancellation_pending" in diagnostics
    assert diagnostics["cancellation_status_unavailable"]["severity"] == "warning"
    monkeypatch.setattr(cli, "WorkspaceService", lambda *args, **kwargs: service)
    assert cli.main(["--workspace", str(service.config.root), "cancel-job", job]) == 0
    assert json.loads(capsys.readouterr().out) == json.loads(json.dumps(asdict(response)))


def test_cancel_propagates_unrelated_poll_errors(running_job, monkeypatch):
    service, job = running_job

    def fail_poll(job_id, deadline):
        raise OSError("Unrelated failure")

    monkeypatch.setattr(service.jobs.ledger, "status", fail_poll)
    with pytest.raises(OSError, match="Unrelated failure"):
        service.cancel_job(job)
    assert service.jobs._stopped(job)


def test_interrupted_launch_is_recovered_but_unowned_running_job_is_reserved(workspace, monkeypatch):
    config = replace(
        workspace,
        execution_limits=ExecutionLimits(enabled=True),
        toolchain=ToolchainConfig(java=workspace.root / "Tiny.tla", tla2tools_jar=workspace.root / "Tiny.tla"),
    )
    jobs = JobSupervisor(config, queue_size=0)
    monkeypatch.setattr(jobs, "_launch", lambda job, owner: None)
    request = VerificationRequest(None, "sany", "Tiny.tla")
    abandoned = jobs.submit(request)
    active = jobs.submit(request)
    assert jobs.result(abandoned).outcome == "tool_error"
    with jobs._db() as db:
        db.execute("UPDATE jobs SET state='running' WHERE id=?", (active,))
    assert jobs.job_status(active).recovery_required
    with pytest.raises(ValueError, match="queue is full"):
        jobs.submit(request)
    assert jobs.result(active) is None


def test_legacy_running_record_keeps_its_reservation(workspace):
    jobs = JobSupervisor(workspace)
    job = jobs.submit(VerificationRequest(None, "sany", "Tiny.tla"))
    with jobs._db() as db:
        db.execute("UPDATE jobs SET state='running', result=NULL WHERE id=?", (job,))
        db.execute("ALTER TABLE jobs DROP COLUMN monitored")
    reopened = JobSupervisor(workspace)
    assert reopened.job_status(job).recovery_required
    assert reopened.status(job) == JobState.RUNNING
    assert reopened.result(job) is None


def test_locked_database_does_not_acknowledge_an_unconfirmed_stop(workspace):
    jobs = JobSupervisor(workspace)
    job = jobs.submit(VerificationRequest(None, "sany", "Tiny.tla"))
    with jobs._db() as db:
        db.execute("BEGIN EXCLUSIVE")
        fresh = JobSupervisor(workspace)
        started = time.monotonic()
        with pytest.raises(TimeoutError, match="Could not confirm cancellation"):
            fresh.cancel_status(job, started + 0.1)
        assert time.monotonic() - started < 0.5
    assert not jobs._stopped(job)


def test_retention_failure_is_not_masked_by_cancellation(workspace, monkeypatch):
    jobs = JobSupervisor(workspace)

    def fail_retention(job_id):
        with jobs._db() as db:
            db.execute("UPDATE jobs SET stop=1 WHERE id=?", (job_id,))
        raise OSError("disk full")

    monkeypatch.setattr(jobs.runtime, "retain", fail_retention)
    job = jobs.submit(VerificationRequest(None, "sany", "Tiny.tla"))
    assert jobs.status(job) == JobState.FAILED
    assert "disk full" in jobs.result(job).diagnostics[0]


def test_verification_and_proof_policy_load_without_adapters():
    subprocess.run([sys.executable, "-I", "-c", '''
import sys
class RejectAdapters:
    def find_spec(self, name, path=None, target=None):
        if name.startswith(("tla_mcp.adapters", "mcp", "pydantic", "sqlite3")):
            raise ImportError(name)
sys.meta_path.insert(0, RejectAdapters())
from tla_mcp.job_service import JobService
from tla_mcp.proof_context import ProofQueries
from tla_mcp.verification_policy import Execution, JobState, Verdict, VerificationRequest, terminal_result

state, result = terminal_result("job", VerificationRequest("snapshot", "tlapm", "Tiny.tla"),
                                Execution(Verdict("passed")), True)
assert state == JobState.CANCELLED and result.snapshot_id == "snapshot"
'''], check=True)


def test_terminal_cancel_bounds_slow_freshness_capture(workspace, monkeypatch):
    service = WorkspaceService(workspace)
    job = service.jobs.submit(VerificationRequest(None, "sany", "Tiny.tla"))
    release = Event()
    finished = Event()
    current = service._current

    def slow_capture():
        try:
            release.wait(2)
            return current()
        finally:
            finished.set()

    monkeypatch.setattr(service, "_current", slow_capture)
    monkeypatch.setattr("tla_mcp.service.CANCEL_TIMEOUT", 0.1)
    try:
        start = time.monotonic()
        response = service.cancel_job(job)
        assert time.monotonic() - start < 0.5
        assert response.items[0]["result"]["outcome"] == "unavailable"
        assert response.stale is None
        assert any(d["code"] == "freshness_unavailable" for d in response.diagnostics)
    finally:
        release.set()
        assert finished.wait(2)
