import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace

import pytest

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.verification import JobState, JobSupervisor, VerificationRequest
from tla_mcp.workspace import capture_workspace

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper")


def wait_for(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if value := predicate():
            return value
        time.sleep(0.03)
    pytest.fail("Verification did not reach expected state")


def runner(tmp_path, body):
    java = tmp_path / "java"
    java.write_text(f"#!{sys.executable}\n" + body)
    java.chmod(0o700)
    (tmp_path / "Tiny.tla").write_text("---- MODULE Tiny ----\nX == TRUE\n====\n")
    jar = tmp_path / "tools.jar"
    jar.touch()
    config = WorkspaceConfig(
        tmp_path, toolchain=ToolchainConfig(java, jar), execution_limits=ExecutionLimits(enabled=True)
    )
    jobs = JobSupervisor(config)
    return jobs, VerificationRequest(capture_workspace(config)[1].id, "sany", "Tiny.tla")


@pytest.mark.parametrize("cancel", [True, False])
def test_process_tree_and_queued_cancellation(tmp_path, cancel):
    workspace = tmp_path / "Project α"
    workspace.mkdir()
    jobs, request = runner(
        workspace,
        """
import os, sys, time, signal
from pathlib import Path
assert "JAVA_TOOL_OPTIONS" not in os.environ
assert "-Xmx128m" in sys.argv
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child:
    Path("pids").write_text(f"{os.getpid()} {child}")
time.sleep(60)
""",
    )
    request = replace(request, memory_mib=128, timeout_seconds=10 if cancel else 2)
    first = jobs.submit(request)
    pids = wait_for(lambda: next((jobs.root / first).glob("*/pids"), None))
    ids = list(map(int, pids.read_text().split()))
    second = jobs.submit(request)
    assert jobs.status(second) == JobState.QUEUED
    assert jobs.cancel(second) == jobs.cancel(second) == JobState.CANCELLED
    if cancel:
        assert jobs.cancel(first) == JobState.CANCELLED
    result = wait_for(lambda: jobs.result(first))
    assert result.outcome == ("cancelled" if cancel else "timed_out")
    assert jobs.cancel(first) == jobs.status(first)
    for pid in ids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert not list((jobs.root / second).iterdir())
    assert not any(path.is_dir() for path in (jobs.root / first).iterdir())


def test_crash_and_changed_queued_input(tmp_path):
    jobs, request = runner(
        tmp_path,
        """
import time
from pathlib import Path
Path("started").touch()
time.sleep(1)
raise SystemExit(42)
""",
    )
    first = jobs.submit(request)
    wait_for(lambda: next((jobs.root / first).glob("*/started"), None))
    second = jobs.submit(request)
    (tmp_path / "Tiny.tla").write_text("---- MODULE Tiny ----\nX == FALSE\n====\n")
    assert wait_for(lambda: jobs.result(first)).outcome == "tool_error"
    assert wait_for(lambda: jobs.result(second)).outcome == "invalid_input"
    assert not (jobs.root / second / "stdout").exists()


def test_monitor_recovers_worker_loss_after_cli_exit(tmp_path):
    jobs, request = runner(tmp_path, '''
import os, signal, time
from pathlib import Path
if Path(__file__).with_name("second").exists():
    print("Semantic processing of module Tiny")
    raise SystemExit(0)
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child:
    monitor = os.getppid()
    children = Path(f"/proc/{monitor}/task/{monitor}/children").read_text().split()
    worker, = [pid for pid in children if int(pid) != os.getpid()]
    Path("pids").write_text(f"{worker} {os.getpid()} {child}")
time.sleep(60)
''')
    args = [sys.executable, "-m", "tla_mcp.main", "--workspace", str(tmp_path),
            "--java", str(tmp_path / "java"), "--tla2tools-jar", str(tmp_path / "tools.jar"),
            "--enable-execution", "submit-verification", "sany", "Tiny.tla"]
    first = json.loads(subprocess.check_output(args, timeout=10))["items"][0]["job_id"]
    pids = wait_for(lambda: next((jobs.root / first).glob("*/pids"), None))
    worker, tool, child = map(int, pids.read_text().split())
    (tmp_path / "second").touch()
    second = jobs.submit(request)
    assert jobs.status(second) == JobState.QUEUED
    os.kill(worker, signal.SIGKILL)
    result = wait_for(lambda: jobs.result(first))
    assert result.outcome == "tool_error"
    assert "worker exited unexpectedly" in result.diagnostics[0]
    assert not (jobs.root / first / "work").exists()
    for pid in (worker, tool, child):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert wait_for(lambda: jobs.result(second)).outcome == "passed"
    assert jobs.cancel(first) == JobState.FAILED
    assert jobs.result(first) == result
