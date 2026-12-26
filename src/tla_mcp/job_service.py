"""Shared verification admission, cancellation and evidence policy."""

import json
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from tla_mcp.domain import Completeness, Diagnostic, QueryPage, Severity, Snapshot, WorkspaceConfig
from tla_mcp.evidence import (
    Freshness,
    RequirementLink,
    StoredEvidence,
    SubmissionEvidence,
    evaluate_freshness,
    input_digest,
    record,
)
from tla_mcp.queries import _bound, _cursor, _offset
from tla_mcp.verification_policy import (
    Execution,
    Job,
    JobState,
    JobStatus,
    JobStoreError,
    Verdict,
    VerificationRequest,
    VerificationResult,
    check_request,
)
from tla_mcp.workspace import capture_workspace

CANCEL_TIMEOUT = 5.0
OBLIGATION_PAGE_JSON_LIMIT = 65_536
OBLIGATION_PREVIEW_TEXT_LIMIT = 8_192
OBLIGATION_PREVIEW_ATTEMPTS = 8
ATTEMPT_PREVIEW_FIELD_LIMIT = 1_024


def _truncate_obligation(item: dict) -> dict:
    """Shorten a freshly decoded oversized record in place, leaving the artifact intact."""
    item["text"] = item["text"][:OBLIGATION_PREVIEW_TEXT_LIMIT]
    item["attempt_count"] = len(item["attempts"])
    item["attempts"] = item["attempts"][-OBLIGATION_PREVIEW_ATTEMPTS:]
    for attempt in item["attempts"]:
        for key in ("text", "hypotheses", "method", "reason"):
            if attempt[key]:
                attempt[key] = attempt[key][:ATTEMPT_PREVIEW_FIELD_LIMIT]
    item["truncated"] = True
    if len(json.dumps(item)) <= OBLIGATION_PAGE_JSON_LIMIT:
        return item
    return {key: item[key] for key in (
        "job_id", "id", "span", "status", "fingerprint", "attempt_count", "truncated"
    )}


class JobLedger(Protocol):
    """Admission, claims and terminal publication are serialized across clients."""

    root: Path

    def admit(self, job_id: str, request: VerificationRequest, *, max_workers: int, queue_size: int,
              provenance: SubmissionEvidence, monitored: bool) -> AbstractContextManager[int | None]: ...
    def history(self, snapshot_id: str, target: str, limit: int,
                offset_for_count: Callable[[int], int]) -> tuple[list[StoredEvidence], int, int]: ...
    def artifact_ids(self, job_id: str) -> dict | None: ...
    def claim(self, job_id: str, max_workers: int) -> bool: ...
    def stopped(self, job_id: str) -> bool: ...
    def status(self, job_id: str, deadline: float | None = None) -> JobStatus: ...
    def stop(self, job_id: str, deadline: float) -> JobStatus: ...
    def finish(self, job_id: str, execution: Execution, artifacts: dict[str, str] | None) -> None: ...


class Manifest(Protocol):
    identity: str

    def for_selection(self, tool: str, target: str, configuration: str | None,
                      proof: str | None) -> list[RequirementLink]: ...


class JobRuntime(Protocol):
    def manifest(self) -> Manifest: ...
    def runner_identity(self, tool: str) -> str: ...
    def unavailable(self, request: VerificationRequest) -> Verdict | None: ...
    def launch(self, job_id: str, owner: int) -> None: ...
    def execute(self, job_id: str, request: VerificationRequest, owner: int | None) -> Execution: ...
    def retain(self, job_id: str) -> dict[str, str]: ...
    def artifacts_match(self, artifacts: dict[str, str]) -> bool: ...
    def read_trace(self, path: Path, offset: int, limit: int, total: int) -> tuple[list[dict], int | None]: ...


class JobService:
    def __init__(self, config: WorkspaceConfig, workspace_id: str, ledger: JobLedger, runtime: JobRuntime,
                 *, queue_size: int = 32):
        if queue_size < 0:
            raise ValueError("Queue capacity must be nonnegative")
        self.config = config
        self.workspace_id = workspace_id
        self.ledger = ledger
        self.runtime = runtime
        self.root = ledger.root
        self.queue_size = queue_size

    def submit(self, request: VerificationRequest) -> str:
        limits = self.config.execution_limits
        request = replace(
            request,
            timeout_seconds=limits.timeout_seconds if request.timeout_seconds is None else request.timeout_seconds,
            memory_mib=limits.memory_mib if request.memory_mib is None else request.memory_mib,
        )
        check_request(request, limits)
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
            manifest = self.runtime.manifest()
            links = manifest.for_selection(request.tool, request.target, request.configuration, request.proof)
            policy = manifest.identity
        except (ValueError, OSError, RecursionError):
            policy, links = None, []
        runner = self.runtime.runner_identity(request.tool)
        unavailable = self.runtime.unavailable(request)
        provenance = SubmissionEvidence(input_digest(snapshot), runner, policy, links)
        with self.ledger.admit(job_id, request, max_workers=limits.max_workers, queue_size=self.queue_size,
                              provenance=provenance, monitored=unavailable is None) as owner:
            if unavailable is not None:
                self._finish(job_id, Execution(unavailable))
            else:
                try:
                    self._launch(job_id, owner)
                except OSError as exc:
                    self._finish(job_id, Execution(Verdict("tool_error", str(exc))))
        return job_id

    def _launch(self, job_id: str, owner: int) -> None:
        self.runtime.launch(job_id, owner)

    def job_status(self, job_id: str) -> JobStatus:
        return self.ledger.status(job_id)

    def job(self, job_id: str) -> Job:
        return self.job_status(job_id).job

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
            policy = self.runtime.manifest().identity
        except (ValueError, OSError, RecursionError) as exc:
            policy = None
            diagnostics.append(Diagnostic("project_manifest", Severity.WARNING, str(exc)))

        def identity(count):
            return json.dumps((self.workspace_id, snapshot_id, target, limit, count))

        def offset_for_count(count):
            return _offset(cursor, identity(count))

        rows, count, offset = self.ledger.history(snapshot_id, target, limit, offset_for_count)
        if cursor and not rows:
            raise ValueError("Invalid evidence cursor")
        items = []
        size = 0
        for stored in rows:
            request, result, provenance = stored.request, stored.result, stored.provenance
            item = record(
                result, request, runner_identity=provenance.runner_identity, policy_identity=provenance.policy_identity,
                links=provenance.links, artifacts=stored.artifacts,
            )
            item = replace(item, input_digest=provenance.input_digest)
            freshness = evaluate_freshness(item, current, runner_identity=self.runtime.runner_identity(request.tool),
                                           policy_identity=policy)
            required = {"stdout", "stderr"} if item.complete else set()
            if result.evidence.get("obligation_count"):
                required.add("obligations.jsonl")
            if result.evidence.get("trace_states"):
                required.add("trace.jsonl")
            if provenance.policy_identity is None or stored.artifacts is None or not required <= item.artifacts.keys() or (
                not self.runtime.artifacts_match(item.artifacts)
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
            next_cursor=_cursor(identity(count), offset + len(items)) if more else None, page_truncated=more,
        )

    def proof_result(self, job_id: str) -> VerificationResult:
        result = self.result(job_id)
        if not result or "obligation_count" not in result.evidence:
            raise ValueError("No TLAPM report for this job")
        return result

    def _artifact(self, job_id: str, name: str) -> Path:
        artifacts = self.ledger.artifact_ids(job_id)
        if artifacts is None:
            return self.root / job_id / name  # Jobs recorded before content-addressed storage.
        if name not in artifacts or not self.runtime.artifacts_match({name: artifacts[name]}):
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
            if len(items) == limit or (items and size + length > OBLIGATION_PAGE_JSON_LIMIT):
                break
            if length > OBLIGATION_PAGE_JSON_LIMIT:
                item = _truncate_obligation(item)
            items.append(item)
            # Charge the original record size so an oversized obligation occupies its own page.
            size += length
        more = offset + len(items) < total
        diagnostics = tuple(Diagnostic("tlapm_report", Severity.WARNING, message) for message in result.diagnostics)
        return QueryPage(
            result.snapshot_id, tuple(items), diagnostics,
            Completeness.COMPLETE if result.evidence["complete"] else Completeness.PARTIAL,
            next_cursor=_cursor(identity, offset + len(items)) if more else None, page_truncated=more,
        )

    def cancel_status(self, job_id: str, deadline: float) -> JobStatus:
        status = self.ledger.stop(job_id, deadline)
        while status.job.state == JobState.RUNNING:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
            try:
                status = self.ledger.status(job_id, deadline)
            except TimeoutError:
                # The stop transaction committed. A contended status read cannot
                # turn that acknowledgement into a failed cancellation request.
                break
            except JobStoreError:
                return replace(status, poll_failed=True)
        return status

    def cancel(self, job_id: str) -> JobState:
        return self.cancel_status(job_id, time.monotonic() + CANCEL_TIMEOUT).job.state

    def counterexample(self, job_id: str, offset: int = 0, limit: int = 50) -> tuple[list[dict], int | None]:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Expected nonnegative offset and limit between 1 and 200")
        result = self.result(job_id)
        if not result or not result.evidence["trace_states"]:
            raise ValueError("No counterexample available for this job")
        total = result.evidence["trace_states"]
        if offset >= total:
            raise ValueError("Counterexample cursor is outside the trace")
        return self.runtime.read_trace(self._artifact(job_id, "trace.jsonl"), offset, limit, total)

    def _claim(self, job_id: str) -> bool:
        return self.ledger.claim(job_id, self.config.execution_limits.max_workers)

    def _stopped(self, job_id: str) -> bool:
        return self.ledger.stopped(job_id)

    def _finish(self, job_id: str, execution: Execution) -> None:
        # Large traces must not block admission or cancellation of other jobs.
        try:
            artifacts = self.runtime.retain(job_id)
        except (ValueError, OSError) as exc:
            artifacts = None
            execution = Execution(Verdict("tool_error", f"Cannot retain verification artifacts: {exc}"),
                                  cleanup_failed=True)
        self.ledger.finish(job_id, execution, artifacts)

    def _run(self, job_id: str, owner: int | None = None) -> None:
        while not self._claim(job_id):
            if self.status(job_id) != JobState.QUEUED:
                return
            time.sleep(0.1)
        execution = self.runtime.execute(job_id, self.job(job_id).request, owner)
        self._finish(job_id, execution)
