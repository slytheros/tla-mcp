"""Snapshot-bound verification jobs shared by the CLI and the MCP server."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from uuid import uuid4

from tla_mcp.adapters import process, tlapm, tlc
from tla_mcp.adapters.artifacts import artifacts_match, read_trace, retain_artifacts, stage_file, stage_sources
from tla_mcp.adapters.project_manifest import load_manifest
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import (
    Completeness,
    Diagnostic,
    ExecutionLimits,
    QueryPage,
    Severity,
    Snapshot,
    ToolchainConfig,
    WorkspaceConfig,
)
from tla_mcp.evidence import Freshness, RequirementLink, evaluate_freshness, input_digest, record
from tla_mcp.proof_context import _assume_clause, proof_selection
from tla_mcp.queries import _bound, _cursor, _offset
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
    proof: str | None = None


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


def _runner_identity(tool: str) -> str:
    adapter = tlapm if tool == "tlapm" else tlc
    digest = sha256()
    for path in (__file__, adapter.__file__, process.__file__, Path(__file__).parent / "adapters/artifacts.py"):
        digest.update(sha256(Path(path).read_bytes()).digest())
    return digest.hexdigest()


def _check_request(request: VerificationRequest, limits: ExecutionLimits) -> None:
    if request.tool not in ("tlc", "sany", "tlapm"):
        raise ValueError("Expected tlc, sany or tlapm")
    if (request.tool == "tlc") != (request.configuration is not None):
        raise ValueError("Only TLC requires a .cfg selection")
    if request.proof is not None and (
        request.tool != "tlapm" or not isinstance(request.proof, str)
        or not request.proof.strip() or not request.proof.isprintable() or len(request.proof) > 1024
    ):
        raise ValueError("Expected a TLAPM theorem or proof step selector")
    if request.tool == "tlapm" and request.memory_mib != limits.memory_mib:
        raise ValueError("TLAPM does not support a per-job JVM heap budget")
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
    if request.tool != "tlc" and request.workers != 1:
        raise ValueError("SANY and TLAPM use one worker")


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
            db.execute("""CREATE TABLE IF NOT EXISTS evidence (
                job_id TEXT PRIMARY KEY REFERENCES jobs(id), input_digest TEXT NOT NULL,
                runner_identity TEXT NOT NULL, policy_identity TEXT, links TEXT NOT NULL, artifacts TEXT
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
        try:
            manifest = load_manifest(self.config.root)
            links = manifest.for_selection(request.tool, request.target, request.configuration, request.proof)
            policy = manifest.identity
        except (ValueError, OSError, RecursionError):
            policy, links = None, []
        runner = _runner_identity(request.tool)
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
            db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, NULL)", (
                job_id, input_digest(snapshot), runner, policy, json.dumps([asdict(link) for link in links])
            ))
        tools = self.config.toolchain
        java = request.tool != "tlapm"
        if not limits.enabled or (java and not (tools.java and tools.tla2tools_jar)) or (not java and not tools.tlapm):
            self._finish(job_id, tlc.Verdict("unavailable", "Verification or its selected toolchain is disabled"))
        elif sys.platform != "linux":
            self._finish(job_id, tlc.Verdict("unavailable", "Process tree cleanup requires Linux"))
        elif java and os.pathsep in str(tools.tla2tools_jar):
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

    def get_evidence(
        self, snapshot_id: str, target: str, limit: int = 50, cursor: str | None = None,
    ) -> QueryPage[dict]:
        try:
            _, current = capture_workspace(self.config)
        except (ValueError, OSError):
            current = None
        return self.evidence_page(snapshot_id, target, limit, cursor, current)

    def evidence_page(
        self, snapshot_id: str, target: str, limit: int, cursor: str | None, current: Snapshot | None,
    ) -> QueryPage[dict]:
        _bound(limit, 200, "limit")
        if not snapshot_id or not target or not target.isprintable() or Path(target).is_absolute() or (
            ".." in Path(target).parts or Path(target).suffix != ".tla" or Path(target).as_posix() != target
        ):
            raise ValueError("Expected a snapshot ID and workspace-relative target")
        diagnostics = []
        try:
            policy = load_manifest(self.config.root).identity
        except (ValueError, OSError, RecursionError) as exc:
            policy = None
            diagnostics.append(Diagnostic("project_manifest", Severity.WARNING, str(exc)))
        with self._db() as db:
            # A queued job can finish ahead of an already returned page. Bind
            # the cursor to the terminal set in the same SQLite read transaction.
            db.execute("BEGIN")
            selection = """FROM jobs LEFT JOIN evidence ON jobs.id=evidence.job_id
                WHERE result IS NOT NULL AND json_extract(request, '$.snapshot_id')=?
                AND json_extract(request, '$.target')=?"""
            (count,) = db.execute("SELECT count(*) " + selection, (snapshot_id, target)).fetchone()
            identity = json.dumps((self.workspace_id, snapshot_id, target, limit, count))
            offset = _offset(cursor, identity)
            rows = db.execute(
                "SELECT request, result, input_digest, runner_identity, policy_identity, links, artifacts "
                + selection + " ORDER BY jobs.rowid LIMIT ? OFFSET ?",
                (snapshot_id, target, limit, offset),
            ).fetchall()
        if cursor and not rows:
            raise ValueError("Invalid evidence cursor")
        items = []
        size = 0
        for request, result, inputs, runner, recorded_policy, links, artifacts in rows:
            request = VerificationRequest(**json.loads(request))
            result = VerificationResult(**json.loads(result))
            item = record(
                result, request, runner_identity=runner, policy_identity=recorded_policy,
                links=[RequirementLink(**link) for link in json.loads(links or "[]")],
                artifacts=json.loads(artifacts or "{}"),
            )
            item = replace(item, input_digest=inputs)
            freshness = evaluate_freshness(item, current, runner_identity=_runner_identity(request.tool),
                                           policy_identity=policy)
            required = {"stdout", "stderr"} if item.complete else set()
            if result.evidence.get("obligation_count"):
                required.add("obligations.jsonl")
            if result.evidence.get("trace_states"):
                required.add("trace.jsonl")
            if recorded_policy is None or artifacts is None or not required <= item.artifacts.keys() or (
                not artifacts_match(self.root, item.artifacts)
            ):
                freshness = Freshness.UNKNOWN
                diagnostics.append(Diagnostic("evidence_unavailable", Severity.WARNING,
                                              f"Missing provenance or changed artifacts for {item.job_id}"))
            data = {**asdict(item), "freshness": freshness}
            size += len(json.dumps(data))
            if items and size > 65536:
                break
            items.append(data)
        more = offset + len(items) < count
        return QueryPage(
            snapshot_id, tuple(items), tuple(diagnostics),
            Completeness.PARTIAL if diagnostics or current is None else Completeness.COMPLETE,
            next_cursor=_cursor(identity, offset + len(items)) if more else None, page_truncated=more,
        )

    def proof_result(self, job_id: str) -> VerificationResult:
        result = self.result(job_id)
        if not result or "obligation_count" not in result.evidence:
            raise ValueError("No TLAPM report for this job")
        return result

    def _artifact(self, job_id: str, name: str) -> Path:
        with self._db() as db:
            row = db.execute("SELECT artifacts FROM evidence WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return self.root / job_id / name  # Jobs recorded before content-addressed storage.
        artifacts = json.loads(row[0] or "{}")
        if name not in artifacts or not artifacts_match(self.root, {name: artifacts[name]}):
            raise ValueError(f"Missing or changed verification artifact: {name}")
        return self.root / "artifacts" / artifacts[name]

    def proof_records(self, result: VerificationResult) -> Iterator[dict]:
        count = result.evidence["obligation_count"]
        if not count:
            return
        number = 0
        with self._artifact(result.job_id, "obligations.jsonl").open() as stream:
            for number, line in enumerate(stream, 1):
                yield json.loads(line)
        if number != count:
            raise ValueError("Incomplete obligation artifact")

    def obligations(self, job_id: str, limit: int = 50, cursor: str | None = None) -> QueryPage[dict]:
        _bound(limit, 200, "limit")
        result = self.proof_result(job_id)
        identity = f"{job_id}.{result.snapshot_id}.{limit}"
        offset = _offset(cursor, identity)
        total = result.evidence["obligation_count"]
        if cursor and offset >= total:
            raise ValueError("Invalid obligation cursor")
        items = []
        size = 0
        for index, item in enumerate(self.proof_records(result)):
            if index < offset:
                continue
            item["job_id"] = job_id
            length = len(json.dumps(item))
            if len(items) == limit or (items and size + length > 65536):
                break
            if length > 65536:
                # Keep the complete record on disk, even when a single sequent exceeds the page budget.
                item["text"] = item["text"][:8192]
                item["attempt_count"] = len(item["attempts"])
                item["attempts"] = item["attempts"][-8:]
                for attempt in item["attempts"]:
                    for key in ("text", "hypotheses", "method", "reason"):
                        if attempt[key]:
                            attempt[key] = attempt[key][:1024]
                item["truncated"] = True
                if len(json.dumps(item)) > 65536:
                    item = {key: item[key] for key in (
                        "job_id", "id", "span", "status", "fingerprint", "attempt_count", "truncated"
                    )}
            items.append(item)
            size += length
        more = offset + len(items) < total
        diagnostics = tuple(Diagnostic("tlapm_report", Severity.WARNING, message) for message in result.diagnostics)
        return QueryPage(
            result.snapshot_id, tuple(items), diagnostics,
            Completeness.COMPLETE if result.evidence["complete"] else Completeness.PARTIAL,
            next_cursor=_cursor(identity, offset + len(items)) if more else None, page_truncated=more,
        )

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
        return read_trace(self._artifact(job_id, "trace.jsonl"), offset, limit, total)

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

    def _finish(self, job_id: str, verdict: tlc.Verdict, *, identity="", digest=None, code=None, evidence=None) -> None:
        # Large traces must not block admission or cancellation of other jobs.
        try:
            artifacts = retain_artifacts(self.root, job_id)
        except (ValueError, OSError) as exc:
            artifacts = None
            verdict = tlc.Verdict("tool_error", f"Cannot retain verification artifacts: {exc}")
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
                {"exit_code": code, "trace_states": verdict.trace_states, **(evidence or {})},
                [verdict.diagnostic[:2000]] if verdict.diagnostic else [],
            )
            db.execute("UPDATE jobs SET state=?, result=? WHERE id=?", (state, json.dumps(asdict(result)), job_id))
            if artifacts is not None:
                db.execute("UPDATE evidence SET artifacts=? WHERE job_id=?", (json.dumps(artifacts), job_id))

    def _run_proof(self, job_id: str, request: VerificationRequest, context_id: str, identity: str, work: Path) -> None:
        selection = tlapm.ProofSelection(request.target)
        if request.proof is not None:
            source = (work / Path(request.target).name).read_text()
            try:
                selection = proof_selection(
                    SQLiteStore(self.config), request.snapshot_id, context_id, request.target, request.proof, source
                )
            except KeyError:
                raise ValueError("Index the selected snapshot before requesting a named proof") from None

        directory = self.root / job_id
        executable = self.config.toolchain.tlapm
        deadline = time.monotonic() + request.timeout_seconds
        probe = work / "probe"
        probe.mkdir()
        help_run = process.run_process([str(executable), "--help"], probe, request.timeout_seconds,
                                       lambda: self._stopped(job_id))
        for name in ("stdout", "stderr"):
            if (probe / name).exists():
                (probe / name).rename(directory / f"help-{name}")
        if help_run.cancelled or help_run.timed_out or help_run.returncode:
            outcome = "cancelled" if help_run.cancelled else "timed_out" if help_run.timed_out else "tool_error"
            self._finish(job_id, tlc.Verdict(outcome, "TLAPM capability probe did not complete"), identity=identity)
            return
        help_text = (directory / "help-stdout").read_text() + "\n" + (directory / "help-stderr").read_text()
        try:
            command = tlapm.command(executable, selection, help_text)
        except RuntimeError as exc:
            self._finish(job_id, tlc.Verdict("unavailable", str(exc)), identity=identity)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._finish(job_id, tlc.Verdict("timed_out", "TLAPM exceeded its time budget"), identity=identity)
            return
        run = process.run_process(command, work, remaining, lambda: self._stopped(job_id))
        for name in ("stdout", "stderr"):
            if (work / name).exists():
                (work / name).rename(directory / name)
        if run.cancelled:
            self._finish(job_id, tlc.Verdict("cancelled"), identity=identity)
            return
        with (directory / "stderr").open("rb") as stream:
            report = tlapm.parse_report(stream.read(tlapm.MAX_REPORT_BYTES + 1), selection, identity)
        strict = "--strict" in command
        if run.timed_out:
            report.outcome, report.diagnostic = "timed_out", "TLAPM exceeded its time budget"
            report.complete = False
        elif run.returncode not in (0, 10, 11, 12) or (run.returncode and report.outcome == "passed"):
            report.outcome, report.diagnostic = "tool_error", f"Unexpected TLAPM exit {run.returncode}"
            report.complete = False
        elif not strict and report.outcome == "passed":
            report.outcome, report.diagnostic = "unavailable", "TLAPM lacks strict incomplete-proof checks"
        with (directory / "obligations.jsonl").open("x") as stream:
            for obligation in report.obligations:
                record = asdict(obligation)
                record["context_id"] = context_id
                for attempt in record["attempts"]:
                    attempt["hypotheses"] = _assume_clause(attempt["text"]) if attempt["text"] else None
                stream.write(json.dumps(record) + "\n")
        statuses = {attempt.freshness for obligation in report.obligations for attempt in obligation.attempts}
        evidence = {
            "cache": "cached" if "cached" in statuses else "fresh" if statuses == {"fresh"} else "unknown",
            "selection": asdict(selection), "context_id": context_id, "strict": strict, "complete": report.complete,
            "reported_count": report.count, "obligation_count": len(report.obligations),
            "missing": report.missing, "omitted": report.omitted,
        }
        self._finish(job_id, tlc.Verdict(report.outcome, report.diagnostic), identity=identity,
                     code=run.returncode, evidence=evidence)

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
                if request.tool == "tlapm":
                    self._run_proof(job_id, request, context.id, snapshot.toolchain_digest, work)
                    return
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
