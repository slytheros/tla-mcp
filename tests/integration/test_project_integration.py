import json
import os
from hashlib import sha256
from pathlib import Path

import pytest

from benchmarks.slytheros.adapter import load_project, read_report, verify_report
from tla_mcp.domain import WorkspaceConfig
from tla_mcp.main import WorkspaceService
from tla_mcp.verification import VerificationRequest


def test_project_links_and_paged_history(tmp_path):
    (tmp_path / "Main.tla").write_text("---- MODULE Main ----\nEXTENDS Lib\n====")
    (tmp_path / "Lib.tla").write_text("---- MODULE Lib ----\n====")
    (tmp_path / "Run.cfg").write_text("INIT Init")
    manifest = tmp_path / ".tla-mcp-project.json"
    data = {
        "schema_version": 1, "policy": "unrecognized",
        "requirements": ["R1"],
        "cases": [{"id": "case1", "tool": "tlc", "target": "Main.tla", "configuration": "Run.cfg"}],
        "links": [{"requirement": "R1", "case": "case1"}],
    }
    manifest.write_text(json.dumps(data))
    service = WorkspaceService(WorkspaceConfig(tmp_path))
    result = service.submit_verification("tlc", "Main.tla", "Run.cfg")
    snapshot = result.snapshot_id
    service.submit_verification("tlapm", "Main.tla")
    service.submit_verification("sany", "Main.tla")
    page = service.get_evidence(snapshot, "Main.tla", 1)
    assert page.next_cursor and page.page_truncated
    item = page.items[0]
    assert item["kind"] == "finite-check" and item["freshness"] == "unknown"
    assert item["links"] == [{"case": "case1", "requirement": "R1", "provenance": "project_declared"}]
    assert not item["project_approved"]
    assert service.get_evidence(snapshot, "Main.tla", 1, page.next_cursor).items[0]["links"] == []
    with pytest.raises(ValueError, match="cursor"):
        service.get_evidence(snapshot, "Lib.tla", 1, page.next_cursor)
    data["links"][0]["requirement"] = "missing"
    manifest.write_text(json.dumps(data))
    assert service.get_evidence(snapshot, "Main.tla").completeness == "partial"
    data["requirements"] = [f"R{i}" for i in range(201)]
    data["links"] = [{"case": "case1", "requirement": name} for name in data["requirements"]]
    manifest.write_text(json.dumps(data))
    service.submit_verification("tlc", "Main.tla", "Run.cfg")
    assert service.get_evidence(snapshot, "Main.tla").completeness == "partial"


def test_late_completion_invalidates_cursor(tmp_path, monkeypatch):
    (tmp_path / "Main.tla").write_text("---- MODULE Main ----\n====")
    service = WorkspaceService(WorkspaceConfig(tmp_path))
    jobs = service.jobs
    request = VerificationRequest(None, "sany", "Main.tla")
    finish = jobs._finish
    monkeypatch.setattr(jobs, "_finish", lambda *args: None)
    pending = jobs.submit(request)
    monkeypatch.setattr(jobs, "_finish", finish)
    jobs.submit(request)
    snapshot = jobs.job(jobs.submit(request)).request.snapshot_id
    page = service.get_evidence(snapshot, "Main.tla", 1)
    jobs.cancel(pending)
    with pytest.raises(ValueError, match="cursor"):
        service.get_evidence(snapshot, "Main.tla", 1, page.next_cursor)


def test_retention_allows_concurrent_cancellation(tmp_path, monkeypatch):
    (tmp_path / "Main.tla").write_text("---- MODULE Main ----\n====")
    service = WorkspaceService(WorkspaceConfig(tmp_path))
    jobs = service.jobs

    def interrupt(root, job_id):
        with jobs._db() as db:
            db.execute("PRAGMA busy_timeout=0")
            db.execute("UPDATE jobs SET stop=1 WHERE id=?", (job_id,))
        return {}

    monkeypatch.setattr("tla_mcp.verification.retain_artifacts", interrupt)
    job = jobs.submit(VerificationRequest(None, "sany", "Main.tla"))
    assert jobs.result(job).outcome == "cancelled"


def test_report_rejects_changed_artifact_and_unsafe_paths(tmp_path):
    artifact = tmp_path / "stdout"
    artifact.write_bytes(b"ok")
    report = {
        "schema_version": 2, "passed": True, "mode": "prove", "suite": "tooling",
        "cases": [{"case": {"id": "proof", "kind": "prove", "expect": "pass"}, "passed": True}],
        "sources": {"models/Main.tla": sha256(b"source").hexdigest()},
        "artifacts": {"stdout": sha256(b"ok").hexdigest()},
        "toolchain": {"acceptance_policy": {"schema_version": 99}},
    }
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(report))
    item = read_report(tmp_path)
    assert item.passed and not item.project_approved
    artifact.write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifact"):
        read_report(tmp_path)
    report["artifacts"] = {"../stdout": sha256(b"ok").hexdigest()}
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="artifact"):
        read_report(tmp_path)


def test_pinned_project_and_scoped_verdict():
    root = os.getenv("TLA_MCP_SLYTHEROS")
    report = os.getenv("TLA_MCP_SLYTHEROS_REPORT")
    python = os.getenv("TLA_MCP_SLYTHEROS_PYTHON")
    if not root or not report or not python:
        pytest.skip("Set TLA_MCP_SLYTHEROS, TLA_MCP_SLYTHEROS_REPORT and TLA_MCP_SLYTHEROS_PYTHON")
    project = load_project(Path(root))
    assert "HLR002" in project.requirements
    assert "AdmissionProof!AdmissionSound" in project.model_refs["FP001"]
    assert "models/synchronization/AdmissionAccepted.cfg" in project.configurations["AC001"]
    assert any(link.requirement == "FP001" and link.provenance == "project_declared" for link in project.links)
    item = verify_report(project, Path(report), python=Path(python))
    assert item.passed and item.scoped and item.complete
    assert not item.project_approved and item.runner_exit == 1
    assert "Scoped formal evidence cannot be accepted" in item.runner_message
    assert item.artifacts["proof-positive/stderr"]
    assert item.report_digest == sha256((Path(report) / "evidence.json").read_bytes()).hexdigest()
    assert len(item.cases) == 7
    assert any(row["case"]["id"] == "proof-false" and row["passed"] for row in item.cases)
