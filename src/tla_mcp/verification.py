"""Composition and isolated monitor entry point for verification jobs."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Thread

from tla_mcp.adapters import process, tlapm, tlc, worker
from tla_mcp.adapters.artifacts import artifacts_match, read_trace, retain_artifacts
from tla_mcp.adapters.job_store import JobStore
from tla_mcp.adapters.project_manifest import load_manifest
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.config import validate_config
from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.job_service import JobService
from tla_mcp.queries import QueryStore
from tla_mcp.verification_policy import (
    Execution,
    Job,
    JobState,
    Verdict,
    VerificationRequest,
    VerificationResult,
)
from tla_mcp.workspace import workspace_identity

__all__ = ["Job", "JobState", "JobSupervisor", "VerificationRequest", "VerificationResult"]


class LocalRuntime:
    def __init__(self, config: WorkspaceConfig, ledger: JobStore, queries: QueryStore | None):
        self.config = config
        self.ledger = ledger
        self.queries = queries

    def manifest(self):
        return load_manifest(self.config.root)

    def runner_identity(self, tool: str) -> str:
        adapter = tlapm if tool == "tlapm" else tlc
        package = Path(__file__).parent
        paths = (
            Path(__file__), package / "verification_policy.py", package / "job_service.py",
            package / "adapters/job_store.py", package / "adapters/artifacts.py",
            Path(worker.__file__), Path(process.__file__), Path(adapter.__file__),
        )
        if tool == "tlapm":
            paths += (package / "proof_context.py",)
        digest = sha256()
        for path in paths:
            digest.update(sha256(path.read_bytes()).digest())
        return digest.hexdigest()

    def unavailable(self, request: VerificationRequest) -> Verdict | None:
        tools = self.config.toolchain
        java = request.tool != "tlapm"
        if not self.config.execution_limits.enabled or (java and not (tools.java and tools.tla2tools_jar)) or (
            not java and not tools.tlapm
        ):
            return Verdict("unavailable", "Verification or its selected toolchain is disabled")
        if sys.platform != "linux":
            return Verdict("unavailable", "Process tree cleanup requires Linux")
        if java and os.pathsep in str(tools.tla2tools_jar):
            return Verdict("unavailable", "The JAR path contains a Java classpath separator")
        return None

    def launch(self, job_id: str, owner: int) -> None:
        # Transfer the locked directory descriptor with the trusted configuration.
        # A lost launch leaves a recoverable queued record, never an untracked tool.
        payload = json.dumps([asdict(self.config), job_id, owner], default=str).encode()
        monitor = subprocess.Popen(
            [sys.executable, "-I", "-m", "tla_mcp.verification"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C.UTF-8"},
            cwd=self.ledger.root,
            pass_fds=(owner,),
            start_new_session=True,
        )
        # This thread only reaps the monitor while the submitter is alive.
        # The monitor itself owns the worker lifecycle and terminal write.
        Thread(target=monitor.wait, daemon=True).start()
        with monitor.stdin:
            monitor.stdin.write(payload)

    def execute(self, job_id: str, request: VerificationRequest, owner: int | None) -> Execution:
        directory = self.ledger.root / job_id
        try:
            queries = self.queries
            if queries is None and request.proof is not None:
                queries = SQLiteStore(self.config)
            runner = worker.ToolRunner(self.config, queries)
            execute = partial(runner.execute, request, directory)
            execution = process.monitor(execute, partial(self.ledger.stopped, job_id), owner)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            execution = Execution(Verdict("tool_error", str(exc)))
        work = directory / "work"
        try:
            if work.exists():
                shutil.rmtree(work)
        except OSError as exc:
            return Execution(Verdict("tool_error", f"Cannot clean verification staging: {exc}"), cleanup_failed=True)
        return execution

    def retain(self, job_id: str) -> dict[str, str]:
        return retain_artifacts(self.ledger.root, job_id)

    def artifacts_match(self, artifacts: dict[str, str]) -> bool:
        return artifacts_match(self.ledger.root, artifacts)

    def read_trace(self, path: Path, offset: int, limit: int, total: int) -> tuple[list[dict], int | None]:
        return read_trace(path, offset, limit, total)


class JobSupervisor(JobService):
    """Wire local adapters for the CLI, MCP and standalone job monitor."""

    def __init__(self, config: WorkspaceConfig, *, queue_size: int = 32, queries: QueryStore | None = None):
        config = validate_config(config)
        workspace_id, _ = workspace_identity(config)
        ledger = JobStore(config.state_dir / f"jobs-{workspace_id}")
        super().__init__(config, workspace_id, ledger, LocalRuntime(config, ledger, queries), queue_size=queue_size)

    def _db(self):
        return self.ledger.connect()


def _monitor() -> None:
    data, job_id, owner = json.load(sys.stdin)
    tools = ToolchainConfig(**{k: Path(v) if v else None for k, v in data["toolchain"].items()})
    config = WorkspaceConfig(
        Path(data["root"]),
        tuple(map(Path, data["source_roots"])),
        tuple(map(Path, data["module_search_paths"])),
        tools,
        Path(data["state_dir"]),
        ExecutionLimits(**data["execution_limits"]),
    )
    jobs = JobSupervisor(config)
    if not os.path.samestat(os.fstat(owner), (jobs.root / job_id).stat()):
        raise ValueError("Monitor ownership does not match the submitted job")
    jobs._run(job_id, owner)


if __name__ == "__main__":
    _monitor()
