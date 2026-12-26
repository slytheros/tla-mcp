"""Verification provenance and freshness, independent of project acceptance."""

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256

from tla_mcp.domain import Provenance, Snapshot
from tla_mcp.verification_policy import VerificationRequest, VerificationResult


class Freshness(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class RequirementLink:
    requirement: str
    case: str
    provenance: Provenance = Provenance.PROJECT_DECLARED


@dataclass(frozen=True)
class SubmissionEvidence:
    input_digest: str | None
    runner_identity: str | None
    policy_identity: str | None
    links: list[RequirementLink]


@dataclass(frozen=True)
class StoredEvidence:
    request: VerificationRequest
    result: VerificationResult
    provenance: SubmissionEvidence
    artifacts: dict[str, str] | None


@dataclass(frozen=True)
class EvidenceRecord:
    job_id: str
    snapshot_id: str
    target: str | None
    kind: str | None
    outcome: str
    complete: bool
    cache: str
    tool_identity: str
    configuration: str | None
    configuration_digest: str | None
    selection: dict
    summary: dict
    artifacts: dict[str, str]
    diagnostics: list[str]
    input_digest: str | None
    runner_identity: str | None
    policy_identity: str | None
    links: list[RequirementLink]
    project_approved: bool = False


def input_digest(snapshot: Snapshot) -> str:
    # Include all resolution candidates. A newly shadowing module can change the
    # binding even if every previously imported file is byte-for-byte identical.
    inputs = (snapshot.workspace_id, snapshot.config_digest, snapshot.source_digests)
    return sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()


def record(
    result: "VerificationResult", request: "VerificationRequest | None" = None, snapshot: Snapshot | None = None,
    *, runner_identity: str | None = "generic-v1", policy_identity: str | None = "none",
    links: list[RequirementLink] | None = None, artifacts: dict[str, str] | None = None,
) -> EvidenceRecord:
    """A result alone carries no trustworthy source closure or execution selection."""
    kinds = {"sany": "semantic-check", "tlc": "finite-check", "tlapm": "deductive-proof"}
    selection = asdict(request) if request else {}
    if "selection" in result.evidence:
        selection["range"] = result.evidence["selection"]
    complete = result.evidence.get("complete", result.outcome in ("passed", "property_violated"))
    return EvidenceRecord(
        result.job_id, result.snapshot_id, request.target if request else None,
        kinds.get(request.tool) if request else None, result.outcome, complete,
        result.evidence.get("cache", "unknown"), result.tool_identity,
        request.configuration if request else None, result.configuration_digest,
        selection, result.evidence, artifacts or {}, result.diagnostics, input_digest(snapshot) if snapshot else None,
        runner_identity, policy_identity, links or [],
    )


def evaluate_freshness(
    record: EvidenceRecord, snapshot: Snapshot | None, *,
    runner_identity: str | None = "generic-v1", policy_identity: str | None = "none",
) -> Freshness:
    if not snapshot or not all((
        record.snapshot_id, record.target, record.kind, record.input_digest, record.tool_identity,
        record.runner_identity, record.policy_identity, runner_identity, policy_identity,
        snapshot.id, snapshot.workspace_id, snapshot.config_digest, snapshot.toolchain_digest,
    )):
        return Freshness.UNKNOWN
    if record.kind == "finite-check" and not (record.configuration and record.configuration_digest):
        return Freshness.UNKNOWN
    sources = dict(snapshot.source_digests)
    if (
        record.snapshot_id != snapshot.id or record.input_digest != input_digest(snapshot)
        or record.tool_identity != snapshot.toolchain_digest or record.target not in sources
        or record.runner_identity != runner_identity or record.policy_identity != policy_identity
        or (record.configuration and sources.get(record.configuration) != record.configuration_digest)
    ):
        return Freshness.STALE
    return Freshness.CURRENT
