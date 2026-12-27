"""Core domain types for tla-mcp.

Pure data definitions (frozen dataclasses, stdlib only) describing the
semantic graph extracted from SANY's ``XMLExporter`` output.  No I/O and no
third-party imports live here.

Identity rules (see docs/design.md):

* ``uid``  -- the numeric SANY UID as a string.  Unique within a single
  export run and deterministic for identical inputs within the supported
  frontend. Edits of the spec can change these UIDs.
* Low-level XML exports use a semantic name as ``sid``. It combines the
  SANY location filename and the uniquename, including any instance prefix.
  Colliding names include a UID suffix. In an AnalysisBatch, sid/id are
  opaque identities scoped to the snapshot and resolution context.
* Spans use 1-based lines/columns with exclusive ends. The XML decoder
  converts the native inclusive coordinates.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Any

#: Bumped whenever the serialized shape changes incompatibly.  Cached
#: analysis graphs carry the schema version and are invalidated on mismatch.
SCHEMA_VERSION = 1


class SymbolKind(StrEnum):
    MODULE = "module"
    #: ``UserDefinedOpKind`` -- operator definition or instance expansion.
    OPERATOR = "operator"
    #: ``OpDeclNode`` -- bound operand declaration (quantified/lambda symbol).
    BOUND = "bound"
    #: ``FormalParamNode`` -- module/operator formal parameters.
    PARAMETER = "parameter"
    #: ``AssumeDef`` -- ASSUME declaration.
    ASSUMPTION = "assumption"
    #: ``TheoremDefNode`` whose uniquename is not ``<n>...``.
    THEOREM = "theorem"
    #: ``TheoremDefNode`` whose uniquename matches ``<n>name``.
    PROOF_STEP = "proof_step"
    #: ``InstanceNode`` -- module instantiation (``X == INSTANCE M WITH ...``).
    INSTANCE = "instance"
    #: ``BuiltInKind`` -- SANY builtin operator (location ``--TLA+ BUILTINS--``).
    BUILTIN = "builtin"
    CONSTANT = "constant"
    VARIABLE = "variable"
    MODULE_INSTANCE = "module_instance"


class RefKind(StrEnum):
    """Why a reference exists, derived from its position in the XML tree."""

    REFERENCE = "reference"
    MODULE_EXPORT = "module_export"
    INSTANCE_FORMAL = "instance_formal"
    INSTANCE_VALUE = "instance_value"
    THEOREM_DEFINITION = "theorem_definition"
    ASSUMPTION_DEFINITION = "assumption_definition"
    #: ``AssumeNode.definition -> AssumeDefRef`` -- a *use* of an ASSUME.
    ASSUMPTION_USE = "assumption_use"
    THEOREM_ASSUMPTION = "theorem_assumption"
    THEOREM_CONCLUSION = "theorem_conclusion"
    PROOF_STEP_ORDER = "proof_step_order"
    PROOF_FACT = "proof_fact"
    PROOF_DEF = "proof_def"
    PROOF_ONLY = "proof_only"


class Severity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class DiagnosticCode(StrEnum):
    UNRESOLVED_REFERENCE = "unresolved_reference"
    MISSING_LOCATION = "missing_location"
    ANONYMOUS_PARAMETER = "anonymous_parameter"
    PROOF_DEF_LOCATION_UNAVAILABLE = "proof_def_location_unavailable"
    PROOF_DEF_WITHOUT_NODE = "proof_def_without_node"
    EXTENDS_HEURISTIC = "extends_heuristic"
    BODY_REFERENCES_DROPPED = "body_references_dropped"
    SANY_WARNING = "sany_warning"
    FRONTEND_UNAVAILABLE = "frontend_unavailable"
    SOURCE_MAPPING_UNAVAILABLE = "source_mapping_unavailable"
    COVERAGE_LIMITATION = "coverage_limitation"


@dataclass(frozen=True, slots=True)
class SourceSpan:
    """A 1-based text span; ``end_line``/``end_column`` are exclusive."""

    path: str
    start_line: int
    start_column: int
    end_line: int
    end_column: int

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SourceSpan:
        return cls(
            path=d["path"],
            start_line=int(d["start_line"]),
            start_column=int(d["start_column"]),
            end_line=int(d["end_line"]),
            end_column=int(d["end_column"]),
        )


@dataclass(frozen=True, slots=True)
class Symbol:
    uid: str
    sid: str
    kind: SymbolKind
    name: str
    module: str
    arity: int = 0
    level: int = 0
    span: SourceSpan | None = None
    #: Raw SANY ``<kind>`` code carried by ``OpDeclNode`` entries.
    kind_code: int | None = None
    context_id: str | None = None
    instance_id: str | None = None
    visibility: str | None = None
    statement: str | None = None
    comments: str | None = None
    # An instantiated symbol keeps its own identity and points to its source declaration.
    origin_id: str | None = None
    instance_path: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return self.sid

    @property
    def qualified_name(self) -> str:
        if self.kind == SymbolKind.MODULE:
            return self.name
        return f"{self.module or 'builtin'}!{self.name}"

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Symbol:
        span = d.get("span")
        return cls(
            uid=d["uid"],
            sid=d["sid"],
            kind=SymbolKind(d["kind"]),
            name=d["name"],
            module=d["module"],
            arity=int(d.get("arity", 0)),
            level=int(d.get("level", 0)),
            span=SourceSpan.from_dict(span) if span else None,
            kind_code=d.get("kind_code"),
            context_id=d.get("context_id"),
            instance_id=d.get("instance_id"),
            visibility=d.get("visibility"),
            statement=d.get("statement"),
            comments=d.get("comments"),
            origin_id=d.get("origin_id"),
            instance_path=tuple(d.get("instance_path", ())),
        )


@dataclass(frozen=True, slots=True)
class Reference:
    source_uid: str
    source_sid: str
    #: ``None`` when SANY emitted a dangling reference (uid not in context).
    target_uid: str | None
    target_sid: str | None
    target_name: str
    ref_tag: str
    kind: RefKind
    module: str
    span: SourceSpan | None = None
    role: str = "use"
    token_span: SourceSpan | None = None
    occurrence: int | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Reference:
        span = d.get("span")
        return cls(
            source_uid=d["source_uid"],
            source_sid=d["source_sid"],
            target_uid=d.get("target_uid"),
            target_sid=d.get("target_sid"),
            target_name=d["target_name"],
            ref_tag=d["ref_tag"],
            kind=RefKind(d["kind"]),
            module=d["module"],
            span=SourceSpan.from_dict(span) if span else None,
            role=d.get("role", "use"),
            token_span=SourceSpan.from_dict(d["token_span"]) if d.get("token_span") else None,
            occurrence=d.get("occurrence"),
        )


@dataclass(frozen=True, slots=True)
class InstanceSubstitution:
    """One ``WITH formal = value`` entry of a module instantiation."""

    formal_uid: str
    formal_name: str
    formal_sid: str | None
    #: References appearing inside the substituted value expression.
    value_refs: tuple[Reference, ...] = ()
    #: Literal numerals encountered in the substituted expression, in source order.
    value_literals: tuple[str, ...] = ()
    value_span: SourceSpan | None = None
    expression: str | None = None
    defaulted: bool | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> InstanceSubstitution:
        return cls(
            formal_uid=d["formal_uid"],
            formal_name=d["formal_name"],
            formal_sid=d.get("formal_sid"),
            value_refs=tuple(Reference.from_dict(r) for r in d.get("value_refs", ())),
            value_literals=tuple(d.get("value_literals", ())),
            value_span=SourceSpan.from_dict(d["value_span"]) if d.get("value_span") else None,
            expression=d.get("expression"),
            defaulted=d.get("defaulted"),
        )


@dataclass(frozen=True, slots=True)
class ModuleInstance:
    #: ``InstanceNode`` elements carry no UID of their own; ``iid`` is the
    #: synthetic id ``"<module>!<name>#instance"``.
    iid: str
    name: str
    module_name: str
    module: str
    span: SourceSpan | None = None
    substitutions: tuple[InstanceSubstitution, ...] = ()
    context_id: str | None = None
    parent_id: str | None = None
    module_id: str | None = None
    owner_uid: str | None = None
    instance_path: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModuleInstance:
        span = d.get("span")
        return cls(
            iid=d["iid"],
            name=d["name"],
            module_name=d["module_name"],
            module=d["module"],
            span=SourceSpan.from_dict(span) if span else None,
            substitutions=tuple(InstanceSubstitution.from_dict(s) for s in d.get("substitutions", ())),
            context_id=d.get("context_id"),
            parent_id=d.get("parent_id"),
            module_id=d.get("module_id"),
            owner_uid=d.get("owner_uid"),
            instance_path=tuple(d.get("instance_path", ())),
        )


@dataclass(frozen=True, slots=True)
class FactRef:
    """One justification inside a ``BY`` clause's ``<facts>`` list.

    ``operator_tag`` records the SANY reference tag (``TheoremDefRef`` for
    proof steps/theorems, ``BuiltInKindRef`` for tokens like ``TRUE``).
    """

    uid: str | None
    name: str
    operator_tag: str
    kind: str
    span: SourceSpan | None = None
    target_id: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> FactRef:
        span = d.get("span")
        return cls(
            uid=d.get("uid"),
            name=d["name"],
            operator_tag=d["operator_tag"],
            kind=d["kind"],
            span=SourceSpan.from_dict(span) if span else None,
            target_id=d.get("target_id"),
        )


@dataclass(frozen=True, slots=True)
class DefRef:
    """One ``DEF name`` justification inside a ``BY`` clause."""

    uid: str | None
    name: str
    ref_tag: str
    span: SourceSpan | None = None
    #: Enclosing BY clause when the exporter omits the DEF occurrence location.
    clause_span: SourceSpan | None = None
    target_id: str | None = None
    occurrence: int | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> DefRef:
        span = d.get("span")
        clause_span = d.get("clause_span")
        return cls(
            uid=d.get("uid"),
            name=d["name"],
            ref_tag=d["ref_tag"],
            span=SourceSpan.from_dict(span) if span else None,
            clause_span=SourceSpan.from_dict(clause_span) if clause_span else None,
            target_id=d.get("target_id"),
            occurrence=d.get("occurrence"),
        )


@dataclass(frozen=True, slots=True)
class ProofStep:
    node_uid: str
    def_uid: str
    #: Uniquename of the step's ``TheoremDefNode``, e.g. ``"<1>HeldSubset"``.
    name: str
    #: Proof level parsed from the name; ``None`` for unnumbered steps.
    level: int | None
    #: ``True`` when the step's source text is a ``QED`` line.  Derived by
    #: the XML walker from the ``$Qed`` builtin reference in the step's
    #: ``TheoremDefNode`` body; the operations layer may confirm from source.
    is_qed: bool
    span: SourceSpan | None = None
    facts: tuple[FactRef, ...] = ()
    defs: tuple[DefRef, ...] = ()
    #: Legacy UID list; BY ONLY is represented by the flag below.
    only: tuple[str, ...] = ()
    by_only: bool = False
    symbol_id: str | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ProofStep:
        span = d.get("span")
        return cls(
            node_uid=d["node_uid"],
            def_uid=d["def_uid"],
            name=d["name"],
            level=d.get("level"),
            is_qed=bool(d.get("is_qed", False)),
            span=SourceSpan.from_dict(span) if span else None,
            facts=tuple(FactRef.from_dict(f) for f in d.get("facts", ())),
            defs=tuple(DefRef.from_dict(x) for x in d.get("defs", ())),
            only=tuple(d.get("only", ())),
            by_only=bool(d.get("by_only", False)),
            symbol_id=d.get("symbol_id"),
        )


@dataclass(frozen=True, slots=True)
class ProofOutline:
    """Proof structure of one top-level theorem."""

    theorem_uid: str
    theorem_sid: str
    steps: tuple[ProofStep, ...] = ()
    #: ``BY`` clause attached directly to the THEOREM line (e.g.
    #: ``THEOREM T == ... BY ONLY SMTT(5)``).
    root_by_facts: tuple[FactRef, ...] = ()
    root_by_defs: tuple[DefRef, ...] = ()
    has_proof_block: bool = False
    root_by_only: bool = False
    # USE/HIDE clauses belong to the enclosing proof, separately from BY.
    directives: tuple[DefRef, ...] = ()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ProofOutline:
        return cls(
            theorem_uid=d["theorem_uid"],
            theorem_sid=d["theorem_sid"],
            steps=tuple(ProofStep.from_dict(s) for s in d.get("steps", ())),
            root_by_facts=tuple(FactRef.from_dict(f) for f in d.get("root_by_facts", ())),
            root_by_defs=tuple(DefRef.from_dict(x) for x in d.get("root_by_defs", ())),
            has_proof_block=bool(d.get("has_proof_block", False)),
            root_by_only=bool(d.get("root_by_only", False)),
            directives=tuple(DefRef.from_dict(x) for x in d.get("directives", ())),
        )


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    uid: str
    name: str
    #: SANY location ``filename`` of the module declaration.
    module_file: str
    is_root: bool
    is_standard: bool
    span: SourceSpan | None = None
    #: Direct ``*Ref`` children of the SANY ModuleNode. This inventory includes
    #: LOCAL declarations and cannot establish visibility outside the module.
    export_uids: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModuleInfo:
        span = d.get("span")
        return cls(
            uid=d["uid"],
            name=d["name"],
            module_file=d["module_file"],
            is_root=bool(d.get("is_root", False)),
            is_standard=bool(d.get("is_standard", False)),
            span=SourceSpan.from_dict(span) if span else None,
            export_uids=tuple(d.get("export_uids", ())),
        )


@dataclass(frozen=True, slots=True)
class ExtendsEdge:
    source: str
    target: str
    #: ``"heuristic"`` -- scraped from module source text (EXTENDS is not
    #: present in the XML export).  ``"instance"`` -- from an XML
    #: ``InstanceNode`` (authoritative).
    provenance: str
    span: SourceSpan | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ExtendsEdge:
        span = d.get("span")
        return cls(
            source=d["source"],
            target=d["target"],
            provenance=d["provenance"],
            span=SourceSpan.from_dict(span) if span else None,
        )


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    severity: str
    message: str
    span: SourceSpan | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Diagnostic:
        span = d.get("span")
        return cls(
            code=d["code"],
            severity=d["severity"],
            message=d["message"],
            span=SourceSpan.from_dict(span) if span else None,
        )


@dataclass(frozen=True, slots=True)
class StructuralFact:
    owner_uid: str
    target_uid: str
    kind: RefKind
    span: SourceSpan | None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StructuralFact:
        return cls(data["owner_uid"], data["target_uid"], RefKind(data["kind"]),
                   SourceSpan.from_dict(data["span"]) if data["span"] else None)


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    """The full semantic bundle for one spec export."""

    root_module: str
    schema_version: int = SCHEMA_VERSION
    modules: tuple[ModuleInfo, ...] = ()
    symbols: tuple[Symbol, ...] = ()
    references: tuple[Reference, ...] = ()
    instances: tuple[ModuleInstance, ...] = ()
    proofs: tuple[ProofOutline, ...] = ()
    extends: tuple[ExtendsEdge, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    stats: dict[str, Any] = None  # type: ignore[assignment]
    scanned_owners: tuple[str, ...] | None = None
    dropped_uses: tuple[tuple[str, str, RefKind], ...] = ()
    instance_wrappers: dict[str, tuple[SourceSpan, ...]] = field(default_factory=dict)
    structural_facts: tuple[StructuralFact, ...] = ()

    def __post_init__(self) -> None:
        if self.stats is None:
            object.__setattr__(self, "stats", {})

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> AnalysisResult:
        return cls(
            root_module=d["root_module"],
            schema_version=int(d.get("schema_version", SCHEMA_VERSION)),
            modules=tuple(ModuleInfo.from_dict(m) for m in d.get("modules", ())),
            symbols=tuple(Symbol.from_dict(s) for s in d.get("symbols", ())),
            references=tuple(Reference.from_dict(r) for r in d.get("references", ())),
            instances=tuple(ModuleInstance.from_dict(i) for i in d.get("instances", ())),
            proofs=tuple(ProofOutline.from_dict(p) for p in d.get("proofs", ())),
            extends=tuple(ExtendsEdge.from_dict(e) for e in d.get("extends", ())),
            diagnostics=tuple(Diagnostic.from_dict(x) for x in d.get("diagnostics", ())),
            stats=dict(d.get("stats") or {}),
            scanned_owners=tuple(d["scanned_owners"]) if d.get("scanned_owners") is not None else None,
            dropped_uses=tuple((owner, target, RefKind(kind)) for owner, target, kind in d.get("dropped_uses", ())),
            structural_facts=tuple(StructuralFact.from_dict(f) for f in d.get("structural_facts", ())),
            instance_wrappers={uid: tuple(SourceSpan.from_dict(site) for site in sites)
                               for uid, sites in d.get("instance_wrappers", {}).items()},
        )


def to_jsonable(result: AnalysisResult) -> dict[str, Any]:
    """Serialize an :class:`AnalysisResult` to a JSON-safe dict."""
    return json.loads(json.dumps(asdict(result)))


def result_from_json(data: str | bytes) -> AnalysisResult:
    """Rebuild an :class:`AnalysisResult` from cached JSON."""
    return AnalysisResult.from_dict(json.loads(data))


@dataclass(frozen=True, slots=True)
class ToolchainConfig:
    """Explicitly approved tool paths; an absent tool remains unconfigured."""

    java: Path | None = None
    tla2tools_jar: Path | None = None
    tlapm: Path | None = None
    sany_helper: Path | None = None


@dataclass(frozen=True, slots=True)
class ExecutionLimits:
    enabled: bool = False
    timeout_seconds: int = 120
    max_workers: int = 1
    memory_mib: int = 1024


@dataclass(frozen=True, slots=True)
class WorkspaceConfig:
    root: Path
    source_roots: tuple[Path, ...] = (Path("."),)
    module_search_paths: tuple[Path, ...] = ()
    toolchain: ToolchainConfig = ToolchainConfig()
    state_dir: Path = Path(".tla-mcp-state")
    execution_limits: ExecutionLimits = ExecutionLimits()


@dataclass(frozen=True, slots=True)
class ResolutionContext:
    id: str
    #: Workspace-relative file path, including the .tla suffix.
    root_module: str
    ordered_library_paths: tuple[Path, ...]


class Completeness(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


def combined_coverage(values: Iterable[Completeness]) -> Completeness:
    """An empty scope is complete. Mixed coverage is partial."""
    statuses = set(values)
    if not statuses:
        return Completeness.COMPLETE
    return statuses.pop() if len(statuses) == 1 else Completeness.PARTIAL


@dataclass(frozen=True, slots=True)
class CoverageDetails:
    """Coverage within the supported semantic graph, independent of query bounds."""

    bindings: Completeness
    locations: Completeness
    instances: Completeness
    token_edges: int = 0
    application_edges: int = 0
    missing_edges: int = 0
    instance_count: int = 0
    instance_gaps: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageDetails:
        return cls(**{**data, "bindings": Completeness(data["bindings"]),
                      "locations": Completeness(data["locations"]), "instances": Completeness(data["instances"])})


@dataclass(frozen=True, slots=True)
class Snapshot:
    id: str
    workspace_id: str
    #: Sorted (logical path, SHA-256 hex digest) pairs, including library inputs.
    source_digests: tuple[tuple[str, str], ...]
    toolchain_digest: str
    config_digest: str
    # Coverage is publication metadata, independent of the captured input identity.
    completeness: Completeness = field(default=Completeness.UNAVAILABLE, compare=False)


class EdgeKind(StrEnum):
    CONTAINS = "contains"
    EXTENDS_MODULE = "extends_module"
    INSTANTIATES_MODULE = "instantiates_module"
    SUBSTITUTES = "substitutes"
    REFERENCES = "references"
    CITES = "cites"
    EXPANDS = "expands"


class Provenance(StrEnum):
    RESOLVED = "resolved"
    CONSERVATIVE = "conservative"
    HEURISTIC = "heuristic"
    PROJECT_DECLARED = "project_declared"


@dataclass(frozen=True, slots=True)
class Edge:
    source_id: str
    target_id: str
    kind: EdgeKind
    provenance: Provenance = Provenance.RESOLVED
    span: SourceSpan | None = None
    detail: str | None = None
    span_kind: str | None = None
    application_span: SourceSpan | None = None
    occurrence: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Edge:
        return cls(
            source_id=data["source_id"], target_id=data["target_id"], kind=EdgeKind(data["kind"]),
            provenance=Provenance(data["provenance"]),
            span=SourceSpan.from_dict(data["span"]) if data["span"] else None,
            detail=data["detail"], span_kind=data["span_kind"],
            application_span=SourceSpan.from_dict(data["application_span"]) if data.get("application_span") else None,
            occurrence=data.get("occurrence"),
        )


def edge_sort_key(edge: Edge) -> tuple[str, str, EdgeKind, str, str, str, int, str]:
    """Order fresh and rebased edges alike, treating missing occurrences as zero."""
    return (
        edge.source_id, edge.target_id, edge.kind, str(edge.span), edge.detail or "", edge.span_kind or "",
        edge.occurrence or 0, str(edge.application_span),
    )


@dataclass(frozen=True, slots=True)
class CoverageGap:
    """A missing relationship, with unknown endpoints left open."""

    reason: str
    owner_id: str | None = None
    target_id: str | None = None
    kind: EdgeKind | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageGap:
        return cls(data["reason"], data.get("owner_id"), data.get("target_id"),
                   EdgeKind(data["kind"]) if data.get("kind") else None)


@dataclass(frozen=True, slots=True)
class AnalysisBatch:
    """Semantic graph for one resolution context of the selected snapshot."""

    context_id: str
    snapshot_id: str
    symbols: tuple[Symbol, ...] = ()
    edges: tuple[Edge, ...] = ()
    diagnostics: tuple[Diagnostic, ...] = ()
    input_digests: tuple[tuple[str, str], ...] = ()
    completeness: Completeness = Completeness.UNAVAILABLE
    instances: tuple[ModuleInstance, ...] = ()
    proofs: tuple[ProofOutline, ...] = ()
    coverage_details: CoverageDetails | None = None
    analysis_version: int = 0
    # A completed scan may have no gaps. Older exporters supply no scan evidence.
    graph_gaps: tuple[CoverageGap, ...] | None = None
    # None means the analyzer did not record the complete resolution inventory.
    bundled_modules: tuple[str, ...] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AnalysisBatch:
        return cls(
            context_id=data["context_id"],
            snapshot_id=data["snapshot_id"],
            symbols=tuple(Symbol.from_dict(symbol) for symbol in data["symbols"]),
            edges=tuple(Edge.from_dict(edge) for edge in data["edges"]),
            diagnostics=tuple(Diagnostic.from_dict(diagnostic) for diagnostic in data["diagnostics"]),
            input_digests=tuple(tuple(item) for item in data["input_digests"]),
            completeness=Completeness(data["completeness"]),
            instances=tuple(ModuleInstance.from_dict(instance) for instance in data["instances"]),
            proofs=tuple(ProofOutline.from_dict(proof) for proof in data["proofs"]),
            coverage_details=CoverageDetails.from_dict(data["coverage_details"]) if data.get("coverage_details") else None,
            analysis_version=data.get("analysis_version", 0),
            bundled_modules=tuple(data["bundled_modules"]) if data.get("bundled_modules") is not None else None,
            graph_gaps=(tuple(CoverageGap.from_dict(g) for g in data["graph_gaps"])
                        if data.get("graph_gaps") is not None else None),
        )


def semantic_identity(snapshot_id: str, context_id: str, kind: str, value: str) -> str:
    """Create a deterministic identity for a frontend-local declaration."""
    return sha256(f"{snapshot_id}:{context_id}:{kind}:{value}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class TraversalItem:
    """One graph edge reached at the given distance from the query origin."""

    edge: Edge
    source: Symbol
    target: Symbol
    distance: int


@dataclass(frozen=True, slots=True)
class QueryCoverage:
    """Coverage of the requested operation within the page's context IDs."""

    operation: str
    subject: str
    status: str
    reasons: tuple[str, ...] = ()
    depth: int | None = None
    edge_kind: str | None = None


@dataclass(frozen=True, slots=True)
class QueryPage[T]:
    """Versioned query result with independent coverage and traversal limits."""

    snapshot_id: str
    items: tuple[T, ...]
    diagnostics: tuple[Diagnostic, ...]
    completeness: Completeness
    next_cursor: str | None = None
    context_ids: tuple[str, ...] = ()
    context_coverage: tuple[tuple[str, Completeness], ...] = ()
    page_truncated: bool = False
    depth_truncated: bool = False
    schema_version: int = SCHEMA_VERSION
    coverage_details: dict[str, CoverageDetails] = field(default_factory=dict)
    query_coverage: QueryCoverage | None = None
    previous_snapshots: dict[str, str] = field(default_factory=dict)
    pending_contexts: tuple[str, ...] = ()
