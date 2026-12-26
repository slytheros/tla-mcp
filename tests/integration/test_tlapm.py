"""Exercise the real worker, index, staged sources and retained Toolbox protocol."""

import json
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.main import WorkspaceService
from tla_mcp.toolchain import discover_toolchain

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper")
FIXTURES = Path(__file__).parents[1] / "fixtures/protocols"
SOURCE = """---- MODULE ProofPositive ----
CONSTANT P
THEOREM Good == P => P
BY P => P, P => P, P => P, TRUE
THEOREM Other == FALSE
PROOF OMITTED
====
"""


@pytest.fixture
def service(tmp_path):
    (tmp_path / "ProofPositive.tla").write_text(SOURCE)
    executable = tmp_path / "tlapm"
    executable.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
if sys.argv[1:] == ["--help"]:
    print("--threads\\n--strict\\n--nofp\\n--printallobs\\n--toolbox\\n--fpp")
    sys.exit()
assert sys.argv[1:-4] == ["--threads", "1", "--nofp", "--printallobs", "--strict", "--fpp"]
assert sys.argv[-4] == "--toolbox"
assert Path(sys.argv[-1]).is_file()
print(" ".join(sys.argv[1:]))
selection = sys.argv[-3:-1]
fixture = Path({str(FIXTURES)!r})
if sys.argv[-1] == "FalseProof.tla":
    report = (fixture / "proof-false.stderr").read_bytes()
    sys.stderr.buffer.write(report)
    sys.exit(0)
assert selection in (["0", "0"], ["3", "4"])
report = (fixture / "proof-positive.stderr").read_bytes()
if selection == ["0", "0"] and "OMITTED" in Path(sys.argv[-1]).read_text():
    report += b'[ERROR]: Proof incomplete in module "ProofPositive": 0 missing, 1 omitted proof step(s).\\n'
sys.stderr.buffer.write(report)
""")
    executable.chmod(0o700)
    tc, _ = discover_toolchain()
    tools = ToolchainConfig(tlapm=executable)
    if tc:
        tools = ToolchainConfig(Path(shutil.which(tc.java)).resolve(), tc.jar, executable)
    return WorkspaceService(WorkspaceConfig(tmp_path, toolchain=tools, execution_limits=ExecutionLimits(enabled=True)))


def finish(service, job):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if result := service.jobs.result(job):
            return result
        time.sleep(0.05)
    pytest.fail("Job did not finish")


def test_module_and_zero_exit_failure(service):
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "incomplete" and result.evidence["omitted"] == 1
    assert result.evidence["selection"]["kind"] == "module"
    assert (service.jobs.root / job / "stderr").read_bytes().startswith(b"@!!BEGIN")
    assert service.get_obligations(job).items[0]["attempts"][0]["freshness"] == "fresh"
    (service.config.root / "FalseProof.tla").write_text(SOURCE.replace("ProofPositive", "FalseProof"))
    failed = service.submit_verification("tlapm", "FalseProof.tla").items[0]["job_id"]
    result = finish(service, failed)
    assert result.outcome == "proof_failed" and result.evidence["exit_code"] == 0
    assert service.get_obligations(failed).items[0]["attempts"][0]["reason"] == "false"


def test_cached_proof_and_manifest_freshness(service):
    executable = service.config.toolchain.tlapm
    executable.write_text(executable.read_text().replace(
        'report = (fixture / "proof-positive.stderr").read_bytes()',
        'report = (fixture / "proof-positive.stderr").read_bytes().replace(b"@!!already:false", b"@!!already:true", 1)',
    ))
    root = service.config.root
    (root / "ProofPositive.tla").write_text(SOURCE.split("THEOREM Other")[0] + "====\n")
    manifest = root / ".tla-mcp-project.json"
    data = {
        "schema_version": 1, "policy": "unknown", "requirements": ["R1"],
        "cases": [{"id": "check", "tool": "tlapm", "target": "ProofPositive.tla"}],
        "links": [{"case": "check", "requirement": "R1"}],
    }
    manifest.write_text(json.dumps(data))
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "passed"
    item = service.get_evidence(result.snapshot_id, "ProofPositive.tla").items[0]
    assert item["cache"] == "cached" and item["freshness"] == "current"
    assert item["links"][0]["requirement"] == "R1" and not item["project_approved"]
    assert item["summary"]["obligation_count"] == 3
    data["policy"] = "new"
    manifest.write_text(json.dumps(data))
    assert service.get_evidence(result.snapshot_id, "ProofPositive.tla").items[0]["freshness"] == "stale"


def test_named_proof_and_actual_context(service):
    if not service.config.toolchain.java:
        pytest.skip("SANY required for named proofs")
    snapshot = service.refresh_index().snapshot_id
    job = service.submit_verification("tlapm", "ProofPositive.tla", proof="ProofPositive!Good").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "passed", result
    selection = result.evidence["selection"]
    assert (selection["kind"], selection["start_line"], selection["end_line"]) == ("theorem", 3, 4)
    assert result.snapshot_id == snapshot
    first = service.get_obligations(job, 1)
    assert first.next_cursor and first.page_truncated
    assert first.items[0]["attempts"][0]["hypotheses"] == "NEW CONSTANT P,\n       P => P ,\n       TRUE"
    assert service.get_obligations(job, 1, first.next_cursor).items[0]["id"] == 2
    with pytest.raises(ValueError, match="cursor"):
        service.get_obligations(job, 2, first.next_cursor)
    context = service.get_proof_context("Good", job_id=job)
    linked = [item for item in context.items if item["role"] == "obligation"]
    assert len(linked) == 3 and linked[0]["job_id"] == job
    assert linked[0]["text"] == first.items[0]["attempts"][0]["text"]
    assert linked[0]["hypotheses"] == first.items[0]["attempts"][0]["hypotheses"]
    assert not any(d["code"] == "obligation_hypotheses_unavailable" for d in context.diagnostics)
    assert not any(item["role"] == "obligation" for item in service.get_proof_context("Other", job_id=job).items)
    (service.config.root / "ProofPositive.tla").write_text(SOURCE.replace("Good", "NewGood"))
    new = service.refresh_index()
    assert service.get_proof_context("Good", job_id=job).stale
    with pytest.raises(ValueError, match="snapshot"):
        service.get_proof_context("NewGood", snapshot_id=new.snapshot_id, job_id=job)


def test_step_selection_and_ambiguity(service):
    if not service.config.toolchain.java:
        pytest.skip("SANY required for named proofs")
    source = """---- MODULE ProofPositive ----
THEOREM Good == TRUE
<1>a. TRUE
  OBVIOUS
<1>b. QED BY <1>a
THEOREM Other == TRUE
<1>a. TRUE OBVIOUS
<1>b. QED BY <1>a
====
"""
    (service.config.root / "ProofPositive.tla").write_text(source)
    service.refresh_index()
    matches = service.get_definition("ProofPositive!<1>a").items
    assert len(matches) == 2
    selected = next(item for item in matches if item["span"]["start_line"] == 3)
    job = service.submit_verification("tlapm", "ProofPositive.tla", proof=selected["id"]).items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "passed", result
    assert result.evidence["selection"]["kind"] == "proof_step"
    ambiguous = service.submit_verification("tlapm", "ProofPositive.tla", proof="<1>a").items[0]["job_id"]
    assert finish(service, ambiguous).outcome == "invalid_input"


def test_changed_queued_source(service, monkeypatch):
    def edit_before_launch(job, owner):
        (service.config.root / "ProofPositive.tla").write_text(SOURCE.replace("Good", "NewGood"))
        service.jobs._run(job, owner)

    monkeypatch.setattr(service.jobs, "_launch", edit_before_launch)
    job = service.submit_verification("tlapm", "ProofPositive.tla", proof="Good").items[0]["job_id"]
    assert service.jobs.result(job).outcome == "invalid_input"
    assert not (service.jobs.root / job / "help-stdout").exists()


def test_shared_line_does_not_link_unrelated_obligations(service):
    if not service.config.toolchain.java:
        pytest.skip("SANY required for named proofs")
    (service.config.root / "ProofPositive.tla").write_text(
        "---- MODULE ProofPositive ----\nCONSTANT P\n\n"
        "THEOREM First == TRUE OBVIOUS THEOREM Second == TRUE OBVIOUS\n====\n"
    )
    service.refresh_index()
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    assert finish(service, job).outcome == "passed"
    context = service.get_proof_context("Second", job_id=job)
    assert any(item["role"] == "target" for item in context.items)
    assert not any(item["role"] == "obligation" for item in context.items)
    named = service.submit_verification("tlapm", "ProofPositive.tla", proof="Second").items[0]["job_id"]
    assert finish(service, named).outcome == "invalid_input"


def test_partial_report_is_visible_in_proof_context(service):
    if not service.config.toolchain.java:
        pytest.skip("SANY required for named proofs")
    executable = service.config.toolchain.tlapm
    executable.write_text(executable.read_text().replace("sys.stderr.buffer.write(report)\n",
                                                        "sys.stderr.buffer.write(report + b'@!!BEGIN')\n"))
    service.refresh_index()
    job = service.submit_verification("tlapm", "ProofPositive.tla", proof="Good").items[0]["job_id"]
    assert finish(service, job).outcome == "tool_error"
    context = service.get_proof_context("Good", job_id=job)
    assert context.completeness == "partial"
    assert any("Truncated Toolbox frame" in d["message"] for d in context.diagnostics)


def test_mixed_obligations_identify_missing_attempts(service):
    if not service.config.toolchain.java:
        pytest.skip("SANY required for named proofs")
    executable = service.config.toolchain.tlapm
    executable.write_text(executable.read_text().replace(
        "sys.stderr.buffer.write(report)\n",
        "sys.stderr.buffer.write(report.split(b'@!!status:trivial', 1)[0])\n",
    ))
    service.refresh_index()
    job = service.submit_verification("tlapm", "ProofPositive.tla", proof="Good").items[0]["job_id"]
    assert finish(service, job).outcome == "tool_error"
    records = service.get_obligations(job).items
    assert [item["id"] for item in records if not item["attempts"]] == [2, 3]
    context = service.get_proof_context("Good", job_id=job)
    assert [item["obligation_id"] for item in context.items if item["role"] == "obligation"] == [1]
    warning, = [d for d in context.diagnostics if d["code"] == "obligation_attempts_unavailable"]
    assert "2, 3" in warning["message"]
    assert context.completeness == "partial"
    assert any(d["code"] == "tlapm_report" for d in context.diagnostics)
    first = service.get_proof_context("Good", job_id=job, limit=1)
    assert first.next_cursor
    second = service.get_proof_context("Good", job_id=job, limit=1, cursor=first.next_cursor)
    assert warning in first.diagnostics and warning in second.diagnostics
    assert first.items != second.items
    unrelated = service.get_proof_context("Other", job_id=job)
    assert not any(d["code"] == "obligation_attempts_unavailable" for d in unrelated.diagnostics)


def test_proof_completion_follows_staging_cleanup(service, monkeypatch):
    jobs = service.jobs
    monkeypatch.setattr(jobs, "_launch", jobs._run)
    finish_job = jobs._finish
    observed = []

    def observe(*args, **kwargs):
        finish_job(*args, **kwargs)
        observed.append([p for p in (jobs.root / args[0]).iterdir() if p.is_dir()])

    monkeypatch.setattr(jobs, "_finish", observe)
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    assert observed == [[]]
    assert jobs.result(job).outcome == "incomplete"


@pytest.mark.parametrize("cleanup_error", [False, True])
def test_cancel_during_proof_cleanup_waits_for_terminal_publication(service, monkeypatch, cleanup_error):
    jobs = service.jobs
    monkeypatch.setattr(jobs, "_launch", lambda job, owner: jobs._claim(job))
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    cleanup_started = Event()
    release = Event()
    original = shutil.rmtree

    def pause(path):
        cleanup_started.set()
        assert release.wait(5)
        if cleanup_error:
            raise OSError("cleanup failed")
        original(path)

    monkeypatch.setattr("tla_mcp.verification.shutil", SimpleNamespace(rmtree=pause))
    # Run the tool on the test thread. The production monitor only forks in
    # its isolated interpreter, never in a process with a thread pool.
    from tla_mcp.adapters.process import run_process

    def run_inline(execute, stopped, owner):
        return execute(lambda command, work, timeout: run_process(command, work, timeout, stopped))

    monkeypatch.setattr("tla_mcp.verification.process.monitor", run_inline)
    with ThreadPoolExecutor(max_workers=2) as pool:
        execution = pool.submit(jobs.runtime.execute, job, jobs.job(job).request, None)
        assert cleanup_started.wait(5)
        cancellation = pool.submit(service.cancel_job, job)
        try:
            deadline = time.monotonic() + 2
            while not jobs._stopped(job) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert jobs._stopped(job)
            assert jobs.result(job) is None
            assert not cancellation.done()
        finally:
            release.set()
        jobs._finish(job, execution.result(timeout=5))
        response = cancellation.result(timeout=5)
    result = response.items[0]["result"]
    assert result["outcome"] == ("tool_error" if cleanup_error else "cancelled")
    if cleanup_error:
        assert "cleanup failed" in result["diagnostics"][0]
    else:
        assert not (jobs.root / job / "work").exists()


def test_unsupported_strict_mode_cannot_pass(service):
    executable = service.config.toolchain.tlapm
    executable.write_text(executable.read_text().replace("--strict\\n", "").replace('"--strict", ', ""))
    (service.config.root / "ProofPositive.tla").write_text(SOURCE.split("THEOREM Other")[0] + "====\n")
    job = service.submit_verification("tlapm", "ProofPositive.tla").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "unavailable" and not result.evidence["strict"]
    assert result.evidence["obligation_count"] == 3


def test_cli_round_trip(service):
    root = service.config.root
    args = [sys.executable, "-m", "tla_mcp.main", "--workspace", str(root),
            "--tlapm", str(service.config.toolchain.tlapm), "--enable-execution"]

    def cli(*command):
        return json.loads(subprocess.check_output([*args, *command]))

    job = cli("submit-verification", "tlapm", "ProofPositive.tla")["items"][0]["job_id"]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = cli("get-job-status", job)["items"][0]
        if status["result"]:
            break
        time.sleep(0.05)
    assert status["result"]["outcome"] == "incomplete"
    assert cli("get-obligations", job, "--limit", "1")["items"][0]["status"] == "proved"
