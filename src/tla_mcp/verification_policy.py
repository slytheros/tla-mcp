"""Verification contracts and decisions shared by the service and tool adapters."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from tla_mcp.domain import ExecutionLimits, SourceSpan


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


class JobStoreError(OSError):
    """A job database operation failed for a reason other than lock contention."""


@dataclass(frozen=True)
class JobStatus:
    job: Job
    stop_requested: bool
    recovery_required: bool
    poll_failed: bool = False


@dataclass(frozen=True)
class ProofSelection:
    module: str
    start_line: int = 0
    end_line: int = 0
    symbol_id: str | None = None
    kind: str = "module"

    def __post_init__(self):
        if (self.start_line, self.end_line) != (0, 0) and not 1 <= self.start_line <= self.end_line:
            raise ValueError("Invalid proof line range")

    def contains(self, span: SourceSpan) -> bool:
        return not self.start_line or self.start_line <= span.start_line <= span.end_line <= self.end_line


@dataclass(frozen=True)
class Verdict:
    outcome: str
    diagnostic: str = ""
    trace_states: int = 0


@dataclass(frozen=True)
class Execution:
    """A worker's proposed outcome. Only the monitor can publish it."""

    verdict: Verdict
    identity: str = ""
    digest: str | None = None
    code: int | None = None
    evidence: dict | None = None
    cleanup_failed: bool = False


def check_request(request: VerificationRequest, limits: ExecutionLimits) -> None:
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


def terminal_result(job_id: str, request: VerificationRequest, execution: Execution,
                    stopped: bool) -> tuple[JobState, VerificationResult]:
    """Resolve cancellation inside the terminal transaction, preserving cleanup failures."""
    verdict = execution.verdict
    if stopped and not execution.cleanup_failed:
        verdict = Verdict("cancelled")
    state = {
        "passed": JobState.COMPLETED,
        "property_violated": JobState.COMPLETED,
        "cancelled": JobState.CANCELLED,
        "timed_out": JobState.TIMED_OUT,
    }.get(verdict.outcome, JobState.FAILED)
    result = VerificationResult(
        job_id,
        request.snapshot_id,
        verdict.outcome,
        execution.identity,
        execution.digest,
        {"exit_code": execution.code, "trace_states": verdict.trace_states, **(execution.evidence or {})},
        [verdict.diagnostic[:2000]] if verdict.diagnostic else [],
    )
    return state, result
