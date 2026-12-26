"""Snapshot-bound verification jobs shared by the CLI and the MCP server."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

from tla_mcp.adapters import process, tlc
from tla_mcp.adapters.artifacts import read_trace, stage_file, stage_sources
from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.workspace import capture_workspace, workspace_identity


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class VerificationRequest:
    snapshot_id: str | None
    tool: str
    target: str
    configuration: str | None = None
    timeout_seconds: int | None = None
    memory_mib: int | None = None
    workers: int = 1


@dataclass(frozen=True)
class VerificationResult:
    job_id: str
    snapshot_id: str
    outcome: str
    tool_identity: str
    configuration_digest: str | None
    evidence: dict
    diagnostics: list[str]


@dataclass(frozen=True)
class Job:
    job_id: str
    state: JobState
    request: VerificationRequest
    result: VerificationResult | None


def _check_request(request: VerificationRequest, limits: ExecutionLimits) -> None:
    if request.tool not in ("tlc", "sany"):
        raise ValueError("Expected tlc or sany")
    if (request.tool == "tlc") != (request.configuration is not None):
        raise ValueError("TLC requires a .cfg selection and SANY takes no configuration")
    for value, suffix in ((request.target, ".tla"), (request.configuration, ".cfg")):
        if value is None:
            continue
        path = Path(value)
        if (
            path.is_absolute()
            or ".." in path.parts
            or path.suffix != suffix
            or path.as_posix() != value
            or path.name.startswith(("-", "@"))
            or not value.isprintable()
        ):
            raise ValueError(f"Expected a workspace-relative {suffix} file")
    for name, maximum in (
        ("timeout_seconds", limits.timeout_seconds),
        ("memory_mib", limits.memory_mib),
        ("workers", limits.max_workers),
    ):
        value = getattr(request, name)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{name} must be between 1 and {maximum}")
    if request.tool == "sany" and request.workers != 1:
        raise ValueError("SANY uses one worker")


class JobSupervisor:
    """SQLite serializes admission and terminal transitions across independent clients."""

    def __init__(self, config: WorkspaceConfig, *, queue_size: int = 32):
        self.config = validate_config(config)
        if queue_size < 0:
            raise ValueError("Queue capacity must be nonnegative")
        self.queue_size = queue_size
        self.workspace_id, _ = workspace_identity(self.config)
        self.root = self.config.state_dir / f"jobs-{self.workspace_id}"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_mode & 0o077:
            raise ValueError("Verification storage must be private")
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, request TEXT NOT NULL, state TEXT NOT NULL,
                stop INTEGER NOT NULL DEFAULT 0, result TEXT
            )""")

    @contextmanager
    def _db(self):
        path = self.root / "jobs.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            contained_path(Path(str(path) + suffix), self.root, strict=False)
        with closing(sqlite3.connect(path, timeout=10)) as db, db:
            yield db

    def submit(self, request: VerificationRequest) -> str:
        limits = self.config.execution_limits
        request = replace(
            request,
            timeout_seconds=limits.timeout_seconds if request.timeout_seconds is None else request.timeout_seconds,
            memory_mib=limits.memory_mib if request.memory_mib is None else request.memory_mib,
        )
        _check_request(request, limits)
        contexts, snapshot = capture_workspace(self.config)
        if request.snapshot_id is not None and request.snapshot_id != snapshot.id:
            raise ValueError("Verification requires the current source snapshot")
        request = replace(request, snapshot_id=snapshot.id)
        if not any(c.root_module == request.target for c in contexts):
            raise ValueError("Unknown target in the selected snapshot")
        if request.configuration and request.configuration not in dict(snapshot.source_digests):
            raise ValueError("Unknown configuration in the selected snapshot")
        job_id = uuid4().hex
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute("""SELECT json_extract(request, '$.workers') FROM jobs
                WHERE state='running' OR (state='queued' AND stop=0) ORDER BY rowid""")
            available = limits.max_workers
            queued = 0
            for (workers,) in active:
                available -= workers
                if available < 0:
                    queued += 1
            if request.workers > available and queued >= self.queue_size:
                raise ValueError("Verification queue is full")
            (self.root / job_id).mkdir(mode=0o700)
            db.execute(
                "INSERT INTO jobs(id, request, state) VALUES (?, ?, 'queued')", (job_id, json.dumps(asdict(request)))
            )
        tools = self.config.toolchain
        if not limits.enabled or not tools.java or not tools.tla2tools_jar:
            self._finish(job_id, tlc.Verdict("unavailable", "Verification or its Java toolchain is disabled"))
        elif sys.platform != "linux":
            self._finish(job_id, tlc.Verdict("unavailable", "Process tree cleanup requires Linux"))
        elif os.pathsep in str(tools.tla2tools_jar):
            self._finish(job_id, tlc.Verdict("unavailable", "The JAR path contains a Java classpath separator"))
        else:
            self._launch(job_id)
        return job_id

    def _launch(self, job_id: str) -> None:
        # A separate interpreter lets the CLI return while the job runs. Only trusted
        # launch configuration crosses this pipe. The worker reads the typed selection from SQLite.
        payload = json.dumps([asdict(self.config), job_id], default=str).encode()
        worker = None
        try:
            worker = subprocess.Popen(
                [sys.executable, "-I", "-m", "tla_mcp.verification"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"LANG": "C.UTF-8"},
                cwd=self.root,
                start_new_session=True,
            )
            with worker.stdin:
                worker.stdin.write(payload)
        except OSError as exc:
            if worker is not None:
                worker.wait()
            self._finish(job_id, tlc.Verdict("tool_error", str(exc)))
            return

        def reap():
            if worker.wait():
                self._finish(job_id, tlc.Verdict("tool_error", "Verification worker exited unexpectedly"))

        Thread(target=reap, daemon=True).start()

    def job(self, job_id: str) -> Job:
        with self._db() as db:
            row = db.execute("SELECT state, request, result FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise ValueError("Unknown job for this workspace")
        state, request, result = row
        return Job(
            job_id,
            JobState(state),
            VerificationRequest(**json.loads(request)),
            VerificationResult(**json.loads(result)) if result else None,
        )

    def status(self, job_id: str) -> JobState:
        return self.job(job_id).state

    def result(self, job_id: str) -> VerificationResult | None:
        return self.job(job_id).result

    def cancel(self, job_id: str) -> JobState:
        with self._db() as db:
            row = db.execute(
                """UPDATE jobs SET stop=1 WHERE id=? AND state IN ('queued', 'running')
                RETURNING state""",
                (job_id,),
            ).fetchone()
        if row and row[0] == "queued":
            self._finish(job_id, tlc.Verdict("cancelled"))
        while (state := self.status(job_id)) == JobState.RUNNING:
            time.sleep(0.05)
        return state

    def counterexample(self, job_id: str, offset: int = 0, limit: int = 50) -> tuple[list[dict], int | None]:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Expected nonnegative offset and limit between 1 and 200")
        result = self.result(job_id)
        if not result or not result.evidence["trace_states"]:
            raise ValueError("No counterexample available for this job")
        total = result.evidence["trace_states"]
        if offset >= total:
            raise ValueError("Counterexample cursor is outside the trace")
        return read_trace(self.root / job_id / "trace.jsonl", offset, limit, total)

    def _claim(self, job_id: str) -> bool:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            # Reserve the requested TLC workers in FIFO order across all clients.
            (reserved,) = db.execute(
                """SELECT sum(json_extract(request, '$.workers')) FROM jobs
                WHERE state='running' OR (state='queued' AND stop=0 AND
                rowid <= (SELECT rowid FROM jobs WHERE id=?))""",
                (job_id,),
            ).fetchone()
            if reserved and reserved > self.config.execution_limits.max_workers:
                return False
            return bool(
                db.execute(
                    "UPDATE jobs SET state='running' WHERE id=? AND state='queued' AND stop=0", (job_id,)
                ).rowcount
            )

    def _stopped(self, job_id: str) -> bool:
        with self._db() as db:
            return bool(db.execute("SELECT stop FROM jobs WHERE id=?", (job_id,)).fetchone()[0])

    def _finish(self, job_id: str, verdict: tlc.Verdict, *, identity="", digest=None, code=None) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT request, stop FROM jobs WHERE id=? AND result IS NULL", (job_id,)).fetchone()
            if not row:
                return
            request, stop = row
            if stop:
                verdict = tlc.Verdict("cancelled")
            state = {
                "passed": JobState.COMPLETED,
                "property_violated": JobState.COMPLETED,
                "cancelled": JobState.CANCELLED,
                "timed_out": JobState.TIMED_OUT,
            }.get(verdict.outcome, JobState.FAILED)
            result = VerificationResult(
                job_id,
                json.loads(request)["snapshot_id"],
                verdict.outcome,
                identity,
                digest,
                {"exit_code": code, "trace_states": verdict.trace_states},
                [verdict.diagnostic[:2000]] if verdict.diagnostic else [],
            )
            db.execute("UPDATE jobs SET state=?, result=? WHERE id=?", (state, json.dumps(asdict(result)), job_id))

    def _run(self, job_id: str) -> None:
        while not self._claim(job_id):
            if self._stopped(job_id):
                return
            time.sleep(0.1)
        request = self.job(job_id).request
        directory = self.root / job_id
        try:
            process.enable_subreaper()
        except OSError as exc:
            self._finish(job_id, tlc.Verdict("unavailable", str(exc)))
            return
        try:
            _check_request(request, self.config.execution_limits)
            contexts, snapshot = capture_workspace(self.config)
            if snapshot.id != request.snapshot_id:
                raise ValueError("Snapshot changed while queued")
            context = next((c for c in contexts if c.root_module == request.target), None)
            if context is None:
                raise ValueError("Unknown target in the selected snapshot")
            module = Path(request.target).name
            cfg = None
            digest = None
            with TemporaryDirectory(dir=directory) as temporary:
                work = Path(temporary)
                stage_sources(self.config, context, snapshot, work)
                if request.configuration:
                    cfg = Path(request.configuration).name
                    digest = stage_file(
                        self.config.root / request.configuration,
                        request.configuration,
                        self.config.root,
                        dict(snapshot.source_digests),
                        work / cfg,
                    )
                tools = self.config.toolchain
                command = tlc.command(
                    tools.java, tools.tla2tools_jar, work, module, cfg, request.memory_mib, request.workers
                )
                run = process.run_process(command, work, request.timeout_seconds, lambda: self._stopped(job_id))
                if run.cancelled:
                    verdict = tlc.Verdict("cancelled")
                elif run.timed_out:
                    verdict = tlc.Verdict("timed_out", "Verification exceeded its time budget")
                elif cfg:
                    verdict = tlc.tlc_verdict(work, run.returncode)
                else:
                    verdict = tlc.sany_verdict(work, module, run.returncode)
                for name in ("stdout", "stderr", "trace.jsonl"):
                    if (work / name).exists():
                        (work / name).rename(directory / name)
            self._finish(job_id, verdict, identity=snapshot.toolchain_digest, digest=digest, code=run.returncode)
        except ValueError as exc:
            self._finish(job_id, tlc.Verdict("invalid_input", str(exc)))
        except (OSError, sqlite3.Error, KeyError, RuntimeError) as exc:
            self._finish(job_id, tlc.Verdict("tool_error", str(exc)))


def _worker() -> None:
    data, job_id = json.load(sys.stdin)
    tools = ToolchainConfig(**{k: Path(v) if v else None for k, v in data["toolchain"].items()})
    config = WorkspaceConfig(
        Path(data["root"]),
        tuple(map(Path, data["source_roots"])),
        tuple(map(Path, data["module_search_paths"])),
        tools,
        Path(data["state_dir"]),
        ExecutionLimits(**data["execution_limits"]),
    )
    JobSupervisor(config)._run(job_id)


if __name__ == "__main__":
    _worker()
