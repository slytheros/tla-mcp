"""Transactional job records and Linux monitor ownership for a single workspace."""

import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from tla_mcp.config import contained_path
from tla_mcp.evidence import RequirementLink, StoredEvidence, SubmissionEvidence
from tla_mcp.verification_policy import (
    Execution,
    Job,
    JobState,
    JobStatus,
    JobStoreError,
    Verdict,
    VerificationRequest,
    VerificationResult,
    terminal_result,
)

if sys.platform == "linux":
    import fcntl


class JobStore:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.stat().st_mode & 0o077:
            raise ValueError("Verification storage must be private")
        self._initialized = False

    @staticmethod
    def _initialize(db: sqlite3.Connection) -> None:
        columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
        if "monitored" in columns:
            return
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, request TEXT NOT NULL, state TEXT NOT NULL,
            stop INTEGER NOT NULL DEFAULT 0, result TEXT, monitored INTEGER
        )""")
        # A concurrent initializer may already have finished the migration.
        if not any(row[1] == "monitored" for row in db.execute("PRAGMA table_info(jobs)")):
            db.execute("ALTER TABLE jobs ADD COLUMN monitored INTEGER")
        db.execute("""CREATE TABLE IF NOT EXISTS evidence (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), input_digest TEXT NOT NULL,
            runner_identity TEXT NOT NULL, policy_identity TEXT, links TEXT NOT NULL, artifacts TEXT
        )""")

    @contextmanager
    def connect(self, deadline: float | None = None):
        path = self.root / "jobs.sqlite3"
        for suffix in ("", "-wal", "-shm", "-journal"):
            contained_path(Path(str(path) + suffix), self.root, strict=False)
        timeout = 10 if deadline is None else max(0, deadline - time.monotonic())
        try:
            with closing(sqlite3.connect(path, timeout=timeout)) as db, db:
                if not self._initialized:
                    self._initialize(db)
                    db.commit()
                    self._initialized = True
                    if deadline is not None:
                        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                        db.execute(f"PRAGMA busy_timeout={remaining_ms}")
                yield db
        except sqlite3.OperationalError as exc:
            if deadline is None:
                raise
            # Extended SQLite result codes retain the primary code in the low byte.
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise TimeoutError("Could not confirm cancellation. Retry or check the job status.") from exc
            raise JobStoreError(f"Could not confirm cancellation. Job database error: {exc}") from exc

    @staticmethod
    def _lock(directory: Path) -> int:
        # The open file description survives exec. No PID or wall-clock lease is
        # needed, and the lock disappears when the last owner exits.
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _owned(self, job_id: str) -> bool | None:
        if sys.platform != "linux":
            return False
        try:
            fd = self._lock(self.root / job_id)
        except BlockingIOError:
            return True
        except OSError:
            # Missing or inaccessible storage cannot establish safe recovery.
            return None
        os.close(fd)
        return False

    def _recover_queue(self, db: sqlite3.Connection) -> None:
        # Only new-style queued jobs can be reclaimed this way. A monitor must
        # commit its claim before launching any process. Running jobs may have
        # live descendants even after the monitor has lost its lock.
        rows = db.execute("SELECT id, request, stop FROM jobs WHERE state='queued' AND monitored=1").fetchall()
        for job_id, request, stopped in rows:
            if self._owned(job_id) is False:
                execution = Execution(Verdict("tool_error", "Verification monitor exited before claiming the job"))
                self._publish(db, job_id, request, stopped, execution, {})

    @contextmanager
    def admit(self, job_id: str, request: VerificationRequest, *, max_workers: int, queue_size: int,
              provenance: SubmissionEvidence, monitored: bool) -> Iterator[int | None]:
        owner = None
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._recover_queue(db)
                active = db.execute("""SELECT json_extract(request, '$.workers') FROM jobs
                    WHERE state='running' OR (state='queued' AND stop=0) ORDER BY rowid""")
                available = max_workers
                queued = 0
                for (workers,) in active:
                    available -= workers
                    if available < 0:
                        queued += 1
                if request.workers > available and queued >= queue_size:
                    raise ValueError("Verification queue is full")
                directory = self.root / job_id
                directory.mkdir(mode=0o700)
                if monitored:
                    owner = self._lock(directory)
                db.execute(
                    "INSERT INTO jobs(id, request, state, monitored) VALUES (?, ?, 'queued', ?)",
                    (job_id, json.dumps(asdict(request)), int(monitored)),
                )
                db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, NULL)", (
                    job_id, provenance.input_digest, provenance.runner_identity, provenance.policy_identity,
                    json.dumps([asdict(link) for link in provenance.links]),
                ))
            yield owner
        finally:
            if owner is not None:
                os.close(owner)

    def claim(self, job_id: str, max_workers: int) -> bool:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._recover_queue(db)
            (reserved,) = db.execute("""SELECT sum(json_extract(request, '$.workers')) FROM jobs
                WHERE state='running' OR (state='queued' AND stop=0 AND
                rowid <= (SELECT rowid FROM jobs WHERE id=?))""", (job_id,)).fetchone()
            if reserved and reserved > max_workers:
                return False
            return bool(db.execute(
                "UPDATE jobs SET state='running' WHERE id=? AND state='queued' AND stop=0", (job_id,)
            ).rowcount)

    def stopped(self, job_id: str) -> bool:
        with self.connect() as db:
            return bool(db.execute("SELECT stop FROM jobs WHERE id=?", (job_id,)).fetchone()[0])

    def status(self, job_id: str, deadline: float | None = None) -> JobStatus:
        with self.connect(deadline) as db:
            row = db.execute(
                "SELECT state, request, result, stop, monitored FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
        status = self._status(job_id, row)
        if status.recovery_required and row[-1]:
            # The monitor may have committed the result between the read and
            # the ownership check. Re-read before declaring an active loss.
            with self.connect(deadline) as db:
                if status.job.state == JobState.QUEUED:
                    db.execute("BEGIN IMMEDIATE")
                    self._recover_queue(db)
                row = db.execute(
                    "SELECT state, request, result, stop, monitored FROM jobs WHERE id=?", (job_id,)
                ).fetchone()
            return self._status(job_id, row)
        return status

    def _status(self, job_id: str, row: tuple | None) -> JobStatus:
        if row is None:
            raise ValueError("Unknown job for this workspace")
        state, request, result, stopped, monitored = row
        job = Job(
            job_id, JobState(state), VerificationRequest(**json.loads(request)),
            VerificationResult(**json.loads(result)) if result else None,
        )
        recovery = not result and (monitored is None or (monitored and not self._owned(job_id)))
        return JobStatus(job, bool(stopped), bool(recovery))

    def stop(self, job_id: str, deadline: float) -> JobStatus:
        with self.connect(deadline) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state, request, result, stop, monitored FROM jobs WHERE id=?", (job_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown job for this workspace")
            state, request = row[:2]
            if state in (JobState.QUEUED, JobState.RUNNING):
                db.execute("UPDATE jobs SET stop=1 WHERE id=?", (job_id,))
            if state == JobState.QUEUED:
                self._publish(db, job_id, request, True, Execution(Verdict("cancelled")), {})
            return self._status(job_id, db.execute(
                "SELECT state, request, result, stop, monitored FROM jobs WHERE id=?", (job_id,)
            ).fetchone())

    @staticmethod
    def _publish(db, job_id, request, stopped, execution, artifacts):
        state, result = terminal_result(job_id, VerificationRequest(**json.loads(request)), execution, stopped)
        db.execute("UPDATE jobs SET state=?, result=? WHERE id=?", (state, json.dumps(asdict(result)), job_id))
        if artifacts is not None:
            db.execute("UPDATE evidence SET artifacts=? WHERE job_id=?", (json.dumps(artifacts), job_id))

    def finish(self, job_id: str, execution: Execution, artifacts: dict[str, str] | None) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT request, stop FROM jobs WHERE id=? AND result IS NULL", (job_id,)).fetchone()
            if row:
                self._publish(db, job_id, *row, execution, artifacts)

    def artifact_ids(self, job_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT artifacts FROM evidence WHERE job_id=?", (job_id,)).fetchone()
        return json.loads(row[0] or "{}") if row else None

    def history(self, snapshot_id: str, target: str, limit: int,
                offset_for_count: Callable[[int], int]) -> tuple[list[StoredEvidence], int, int]:
        # Bind the cursor to the terminal set in the same read transaction.
        with self.connect() as db:
            db.execute("BEGIN")
            selection = """FROM jobs LEFT JOIN evidence ON jobs.id=evidence.job_id
                WHERE result IS NOT NULL AND json_extract(request, '$.snapshot_id')=?
                AND json_extract(request, '$.target')=?"""
            (count,) = db.execute("SELECT count(*) " + selection, (snapshot_id, target)).fetchone()
            offset = offset_for_count(count)
            rows = db.execute(
                "SELECT request, result, input_digest, runner_identity, policy_identity, links, artifacts "
                + selection + " ORDER BY jobs.rowid LIMIT ? OFFSET ?",
                (snapshot_id, target, limit, offset),
            ).fetchall()
        records = []
        for request, result, inputs, runner, policy, links, artifacts in rows:
            provenance = SubmissionEvidence(
                inputs, runner, policy, [RequirementLink(**link) for link in json.loads(links or "[]")]
            )
            records.append(StoredEvidence(
                VerificationRequest(**json.loads(request)), VerificationResult(**json.loads(result)),
                provenance, json.loads(artifacts) if artifacts else None,
            ))
        return records, count, offset
