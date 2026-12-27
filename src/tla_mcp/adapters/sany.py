"""Read direct SANY graph records or streaming XML from tla2tools 1.7.4.

Both frontends share symbol, proof and instance assembly. The XML reader
handles the following exporter format.

The export is one flat ``<context>`` of ``<entry>`` records whose bodies
(``OpApplNode`` trees) can be hundreds of megabytes per module -- a 2 GB
export materialised as an ElementTree DOM cost 13 GB RSS (measured).  This
module therefore parses with :mod:`xml.parsers.expat` and never builds the
tree.  Memory is then flat in the number of *entries* plus *structural*
references (module exports, proof justifications, instance substitutions,
theorem parts); the bulk of a large export -- millions of generic body
references -- is tier-2 data, streamed via ``body_ref_sink`` (see
:func:`walk_xml`) instead of retained.  Retaining every body reference
cost 12.8 GB RSS and >4 min on the 2 GB CJF export before this split
(measured).

Verified XML shapes (see docs/design-notes.md and tests/fixtures/xml):

* ``<modules><RootModule>M</RootModule><context><entry>...``
* Every ``<entry>`` starts with ``<UID>``, then exactly one kind element
  (``UserDefinedOpKind``, ``TheoremNode``, ``ModuleNode``, ...).
* ``<location>`` children: ``<column><begin>/<end></column>``,
  ``<line><begin>/<end></line>``, ``<filename>``.  ``end`` values are
  inclusive.  ``BuiltInKind`` locations use the sentinel filename
  ``--TLA+ BUILTINS--`` and zero spans.
* References are ``<XxxRef><UID>n</UID></XxxRef>`` elements; their meaning
  comes from their position in the enclosing tree (see ``_classify``).
* Proof steps are ``TheoremNode`` entries whose ``definition`` points at a
  ``TheoremDefNode`` with a mangled ``<n>Name`` uniquename; the root
  theorem's ``TheoremNode`` carries the ordered ``<steps>`` list.
* ``BY`` justifications: ``by/facts`` (step/theorem references), ``by/defs``
  (``DEF name``), ``by/only`` -- tla2tools 1.7.4 emits an empty
  ``<only/>`` marker for BY ONLY.
* QED *is* detectable: a QED step's ``TheoremDefNode`` body is an
  ``OpApplNode`` whose operator is a ``BuiltInKindRef`` to ``$Qed``.
* ``InstanceNode`` elements (module instantiations) carry no UID; they are
  captured structurally with their ``substs`` (formal/value reference pairs).
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
import xml.parsers.expat
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple

from tla_mcp.adapters.artifacts import SnapshotInputMismatch, StagedSource, stage_sources
from tla_mcp.config import validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    AnalysisResult,
    Completeness,
    CoverageDetails,
    CoverageGap,
    DefRef,
    Diagnostic,
    DiagnosticCode,
    Edge,
    EdgeKind,
    ExtendsEdge,
    FactRef,
    InstanceSubstitution,
    ModuleInfo,
    ModuleInstance,
    ProofOutline,
    ProofStep,
    Reference,
    RefKind,
    ResolutionContext,
    Severity,
    Snapshot,
    SourceSpan,
    StructuralFact,
    Symbol,
    SymbolKind,
    WorkspaceConfig,
    edge_sort_key,
    semantic_identity,
)
from tla_mcp.toolchain import (
    Status,
    Toolchain,
    analysis_command,
    check_command,
    run_process,
    standard_module_names,
    standard_module_source,
)
from tla_mcp.workspace import capture_workspace, workspace_identity

STEP_NAME_RE = re.compile(r"^<(\d+)>(.+)$")
BUILTIN_FILE = "--TLA+ BUILTINS--"
QED_BUILTIN = "$Qed"
#: Elements whose text content we capture (everything else is structure).
TEXT_TAGS = frozenset(
    {"UID", "filename", "uniquename", "module", "begin", "end", "level", "arity", "kind", "RootModule", "IntValue"}
)
#: Entry kinds that become domain symbols.
SYMBOL_KINDS = frozenset(
    {"ModuleNode", "UserDefinedOpKind", "OpDeclNode", "FormalParamNode", "AssumeDef", "TheoremDefNode", "BuiltInKind"}
)
# Element names from the selected tla2tools 1.7.4 exporter schema.
XML_TAGS = frozenset({
    "APSubstInNode", "AssumeDef", "AssumeDefRef", "AssumeNode", "AssumeNodeRef", "AssumeProveNode", "AtNode",
    "BuiltInKind", "BuiltInKindRef", "DecimalNode", "DefStepNode", "FormalParamNode", "FormalParamNodeRef",
    "InstanceNode", "IntValue", "LabelNode", "LetInNode", "ModuleInstanceKind", "ModuleInstanceKindRef",
    "ModuleNode", "ModuleNodeRef", "NewSymbNode", "NumeralNode", "OpApplNode", "OpArgNode", "OpDeclNode",
    "OpDeclNodeRef", "RootModule", "StringNode", "StringValue", "Subst", "SubstInNode", "TheoremDefNode",
    "TheoremDefRef", "TheoremNode", "TheoremNodeRef", "UID", "UseOrHideNode", "UserDefinedOpKind",
    "UserDefinedOpKindRef", "argument", "arity", "assumes", "begin", "body", "bound", "boundSymbols", "boxed",
    "by", "column", "context", "definition", "defs", "end", "entry", "exponent", "facts", "filename", "hide",
    "instFrom", "instTo", "kind", "leibniz", "leibnizparam", "level", "line", "location", "mantissa", "module",
    "modules", "obvious", "omitted", "only", "opDefs", "operands", "operator", "params", "prove", "recursive",
    "stepnumber", "steps", "substs", "suffices", "tuple", "unbound", "uniquename",
})
CHUNK_BYTES = 1 << 20
#: Cap on per-diagnostic repeats so huge exports stay reportable.
MAX_DIAGNOSTIC_SAMPLES = 50
#: Default cap on inline body references when no ``body_ref_sink`` is given
#: (~150 MB worst case).  Small specs stay fully in memory below it.
DEFAULT_MAX_BODY_REFERENCES = 250_000
#: RefKinds that denote *body* occurrences (operator uses inside definition
#: bodies, ``SubstInNode`` expansion bodies) rather than structural facts
#: consumed by ``_build``.  These are streamed/dropped, not retained.
#: ``INSTANCE_FORMAL``/``INSTANCE_VALUE`` reach this set only when they fall
#: through (no active ``InstanceNode`` substitution); inside an instance they
#: are captured structurally by ``_handle_ref`` first.
_BODY_REFKINDS = frozenset(
    {RefKind.REFERENCE, RefKind.INSTANCE_FORMAL, RefKind.INSTANCE_VALUE}
)


class BodyRef(NamedTuple):
    """One streamed tier-2 (body) reference; see :func:`walk_xml`.

    ``span`` is the walker's shared location dict (keys ``filename``,
    ``lb``, ``cb``, ``le``, ``ce``); copy it if you retain the record.
    Targets are deliberately *not* resolved by the walker -- the consumer
    (index layer) owns resolution against the snapshot's symbols.
    """

    source_uid: str
    tag: str
    target_uid: str | None
    kind: RefKind
    span: dict[str, Any] | None


@dataclass
class _EntryRec:
    """A declaration or proof node with its outgoing semantic references."""

    uid: str | None = None
    kind: str | None = None
    level: int | None = None
    uniquename: str | None = None
    arity: int | None = None
    kind_code: int | None = None
    span: dict[str, Any] | None = None
    refs: list[dict[str, Any]] = field(default_factory=list)
    exports: list[str] = field(default_factory=list)
    step_uids: list[str] = field(default_factory=list)
    def_uid: str | None = None
    facts: list[dict[str, Any]] = field(default_factory=list)
    defs: list[dict[str, Any]] = field(default_factory=list)
    only_uids: list[str] = field(default_factory=list)
    by_only: bool = False
    qed_uids: list[str] = field(default_factory=list)
    instances: list[dict[str, Any]] = field(default_factory=list)
    origin_uid: str | None = None


def _make_span(loc: dict[str, Any]) -> SourceSpan:
    return SourceSpan(
        path=str(loc.get("filename", "")),
        start_line=int(loc.get("lb", 0)),
        start_column=int(loc.get("cb", 0)),
        end_line=int(loc.get("le", 0)),
        end_column=int(loc.get("ce", 0)) + 1,
    )


class _Records:
    """Shared semantic records and bounded body-reference retention."""

    def __init__(
        self,
        *,
        body_ref_sink: Callable[[BodyRef], None] | None = None,
        max_body_references: int = DEFAULT_MAX_BODY_REFERENCES,
    ) -> None:
        self.entries: list[_EntryRec] = []
        self.instances: list[dict[str, Any]] = []
        self.root_module = ""
        self.kind_counts: dict[str, int] = {}
        self.anonymous_params = 0
        self.missing_location = 0
        #: Tier-2 (body) reference policy.
        self._body_ref_sink = body_ref_sink
        self._body_cap = max_body_references
        #: ``(owning entry, rec)`` pairs retained inline without a sink.
        self._body_kept: list[tuple[_EntryRec, dict[str, Any]]] = []
        self._body_total = 0
        self._body_dropped = 0
        self.dropped_uses: set[tuple[str, str, RefKind]] = set()
        #: target uid -> occurrence count; bounded by distinct uids, so it
        #: keeps dangling detection possible for streamed/dropped refs.
        self._body_hist: dict[str, int] = {}

    def add_ref(self, entry: _EntryRec, tag: str, uid: str, rk: RefKind, span: dict | None, role: str,
                token: dict | None = None) -> None:
        rec = {"tag": tag, "uid": uid, "span": span, "refkind": rk, "role": role}
        if token:
            rec["token"] = token
        if rk in _BODY_REFKINDS:
            self._body_total += 1
            self._body_hist[uid] = self._body_hist.get(uid, 0) + 1
            if self._body_ref_sink is not None:
                self._body_ref_sink(BodyRef(entry.uid or "", tag, uid, rk, span))
            elif len(self._body_kept) < self._body_cap:
                self._body_kept.append((entry, rec))
            else:
                self._body_dropped += 1
                # Keep endpoints, never the discarded source text or occurrence data.
                self.dropped_uses.add((entry.uid or "", uid, rk))
            return
        entry.refs.append(rec)
        if rk == RefKind.MODULE_EXPORT:
            entry.exports.append(uid)
        elif rk == RefKind.PROOF_STEP_ORDER:
            entry.step_uids.append(uid)
        elif rk == RefKind.THEOREM_DEFINITION:
            entry.def_uid = uid
        elif rk == RefKind.PROOF_FACT:
            entry.facts.append(rec)
        elif rk == RefKind.PROOF_DEF:
            rec["occurrence"] = len(entry.defs)
            entry.defs.append(rec)
        elif rk == RefKind.PROOF_ONLY:
            entry.only_uids.append(uid)

    def add_entry(self, entry: _EntryRec) -> None:
        kind = entry.kind or "?"
        self.kind_counts[kind] = self.kind_counts.get(kind, 0) + 1
        if entry.span is None:
            if kind == "FormalParamNode":
                self.anonymous_params += 1
            elif kind != "BuiltInKind":
                self.missing_location += 1
        self.entries.append(entry)

    # -- record assembly -------------------------------------------------
    @staticmethod
    def _module_of(entry: _EntryRec) -> str:
        """SANY location filename == module name; builtins use a sentinel."""
        if entry.span is None:
            return ""
        path = str(entry.span.get("filename", ""))
        return "" if path == BUILTIN_FILE else path

    @staticmethod
    def _symbol_kind(entry: _EntryRec) -> SymbolKind:
        kind = entry.kind
        if kind == "ModuleNode":
            return SymbolKind.MODULE
        if kind == "UserDefinedOpKind":
            return SymbolKind.OPERATOR
        if kind == "OpDeclNode":
            return SymbolKind.BOUND
        if kind == "FormalParamNode":
            return SymbolKind.PARAMETER
        if kind == "AssumeDef":
            return SymbolKind.ASSUMPTION
        if kind == "BuiltInKind":
            return SymbolKind.BUILTIN
        if kind == "TheoremDefNode":
            if entry.uniquename and STEP_NAME_RE.match(entry.uniquename):
                return SymbolKind.PROOF_STEP
            return SymbolKind.THEOREM
        return SymbolKind.OPERATOR

    def _build(self, *, standard_names: frozenset[str], xml_bytes: int, parse_seconds: float,
               include_unnamed: bool = False) -> AnalysisResult:
        by_uid: dict[str, _EntryRec] = {}
        for entry in self.entries:
            if entry.uid is not None:
                if entry.uid in by_uid:
                    raise ValueError(f"Duplicate SANY UID {entry.uid}")
                by_uid[entry.uid] = entry

        # --- stable ids for symbol entries (collision -> "#<uid>" suffix) ---
        sym_entries = [e for e in self.entries if e.kind in SYMBOL_KINDS and e.uid is not None]
        # SANY supplies a node UID even when an unnamed QED or theorem
        # has no separate definition. Keep its outgoing references attached
        # to that node, without inventing a declaration or a proof label.
        unnamed: dict[str, SymbolKind] = {}
        if include_unnamed:
            step_uids = {uid for entry in self.entries for uid in entry.step_uids}
            for uid, entry in by_uid.items():
                if entry.kind == "TheoremNode" and entry.def_uid is None:
                    unnamed[uid] = SymbolKind.PROOF_STEP if uid in step_uids else SymbolKind.THEOREM
                elif entry.kind == "AssumeNode" and entry.def_uid is None and not any(
                    ref["refkind"] == RefKind.ASSUMPTION_USE for ref in entry.refs
                ):
                    unnamed[uid] = SymbolKind.ASSUMPTION
            sym_entries.extend(by_uid[uid] for uid in unnamed)
        base_sid: dict[str, str] = {}
        counts: dict[str, int] = {}
        for entry in sym_entries:
            module = self._module_of(entry)
            name = entry.uniquename or f"#{entry.uid}"
            if entry.kind == "ModuleNode":
                # Documented exception: a module's sid is its bare name.
                base = name
            elif entry.kind == "BuiltInKind":
                base = f"builtin!{name}"
            elif module:
                base = f"{module}!{name}"
            else:
                base = f"anonymous!{name}"
            base_sid[entry.uid] = base
            counts[base] = counts.get(base, 0) + 1
        sid_of: dict[str, str] = {}
        for entry in sym_entries:
            base = base_sid[entry.uid]
            sid_of[entry.uid] = f"{base}#{entry.uid}" if counts[base] > 1 else base

        # --- symbols ---
        symbols: list[Symbol] = []
        sym_by_uid: dict[str, Symbol] = {}
        for entry in sym_entries:
            span = _make_span(entry.span) if entry.span else None
            symbol = Symbol(
                uid=entry.uid or "",
                sid=sid_of.get(entry.uid, ""),
                kind=unnamed.get(entry.uid) or self._symbol_kind(entry),
                name=entry.uniquename or (f"#{entry.uid}" if entry.uid in unnamed else ""),
                module=self._module_of(entry),
                arity=entry.arity or 0,
                level=entry.level or 0,
                span=span,
                kind_code=entry.kind_code,
                origin_id=sid_of.get(entry.origin_uid),
            )
            symbols.append(symbol)
            sym_by_uid[symbol.uid] = symbol

        # --- modules ---
        modules: list[ModuleInfo] = []
        file_to_module: dict[str, str] = {}
        for entry in self.entries:
            if entry.kind != "ModuleNode" or entry.uid is None:
                continue
            name = entry.uniquename or ""
            module_file = str(entry.span["filename"]) if entry.span and "filename" in entry.span else name
            modules.append(
                ModuleInfo(
                    uid=entry.uid,
                    name=name,
                    module_file=module_file,
                    is_root=name == self.root_module,
                    is_standard=name in standard_names,
                    span=_make_span(entry.span) if entry.span else None,
                    export_uids=tuple(entry.exports),
                )
            )
            file_to_module[module_file] = name

        # --- references ---
        def entry_sid(entry: _EntryRec) -> str:
            if entry.uid is not None and entry.uid in sid_of:
                return sid_of[entry.uid]
            if entry.kind == "TheoremNode" and entry.def_uid is not None and entry.def_uid in sid_of:
                # Attribute a TheoremNode's refs to its definition's sid.
                return sid_of[entry.def_uid]
            return f"uid#{entry.uid}" if entry.uid is not None else ""

        references: list[Reference] = []
        dangling: list[dict[str, Any]] = []

        def ref_record(owner: _EntryRec, ref: dict[str, Any]) -> Reference | None:
            """Resolve one rec to a Reference; ``None`` when it dangles."""
            target_uid = ref["uid"]
            target = by_uid.get(target_uid) if target_uid is not None else None
            if target_uid is not None and target is None:
                return None
            target_sym = sym_by_uid.get(target_uid) if target_uid is not None else None
            return Reference(
                source_uid=owner.uid or "",
                source_sid=entry_sid(owner),
                target_uid=target_uid,
                target_sid=target_sym.sid if target_sym is not None else None,
                target_name=(target.uniquename or "") if target is not None else "",
                ref_tag=ref["tag"],
                kind=ref["refkind"],
                module=self._module_of(owner),
                span=_make_span(ref["span"]) if ref["span"] and ref["refkind"] != RefKind.PROOF_DEF else None,
                role=ref.get("role", "use"),
                token_span=_make_span(ref["token"]) if ref.get("token") else None,
                occurrence=ref.get("occurrence"),
            )

        for entry in self.entries:
            for ref in entry.refs:
                target_uid = ref["uid"]
                if target_uid is not None and target_uid not in by_uid:
                    dangling.append(ref)
                    continue
                resolved = ref_record(entry, ref)
                if resolved is not None:
                    references.append(resolved)
        # Inline body references (no sink, under the cap) join the same list.
        # Their dangling ones are covered by the aggregate body histogram.
        for owner, ref in self._body_kept:
            resolved = ref_record(owner, ref)
            if resolved is not None:
                references.append(resolved)

        # Aggregate dangling check for streamed/dropped body references: the
        # bounded histogram is the only per-target information retained.
        body_dangling_refs = 0
        body_dangling_uids = 0
        for uid, count in self._body_hist.items():
            if uid not in by_uid:
                body_dangling_uids += 1
                body_dangling_refs += count

        # --- module instances (InstanceNode elements; no UID of their own) ---
        instances: list[ModuleInstance] = []
        extends: list[ExtendsEdge] = []
        seen_edges: set[tuple[str, str]] = set()
        for inst in self.instances:
            owner: _EntryRec | None = inst["owner"]
            owner_module = self._module_of(owner) if owner is not None else ""
            module = (str(inst["span"]["filename"]) if inst["span"] and "filename" in inst["span"] else "") or owner_module
            name = inst["uniquename"] or ""
            iid = f"{module}!{name}#instance"
            substitutions: list[InstanceSubstitution] = []
            for subst in inst["substs"]:
                formal = subst["formal"]
                formal_uid = formal["uid"] if formal and formal["uid"] is not None else ""
                formal_target = by_uid.get(formal_uid) if formal_uid else None
                formal_sym = sym_by_uid.get(formal_uid) if formal_uid else None
                value_refs: list[Reference] = []
                for ref in subst["value_refs"]:
                    value_target = by_uid.get(ref["uid"]) if ref["uid"] is not None else None
                    value_sym = sym_by_uid.get(ref["uid"]) if ref["uid"] is not None else None
                    value_refs.append(
                        Reference(
                            source_uid=owner.uid if owner is not None and owner.uid is not None else "",
                            source_sid=iid,
                            target_uid=ref["uid"],
                            target_sid=value_sym.sid if value_sym is not None else None,
                            target_name=(value_target.uniquename or "") if value_target is not None else "",
                            ref_tag=ref["tag"],
                            kind=ref["refkind"],
                            module=module,
                            span=_make_span(ref["span"]) if ref["span"] else None,
                        )
                    )
                substitutions.append(
                    InstanceSubstitution(
                        formal_uid=formal_uid,
                        formal_name=(formal_target.uniquename or "") if formal_target is not None else "",
                        formal_sid=formal_sym.sid if formal_sym is not None else None,
                        value_refs=tuple(value_refs),
                        value_literals=tuple(subst["value_literals"]),
                        value_span=_make_span(subst["value_span"]) if subst["value_span"] else None,
                        defaulted=subst.get("defaulted"),
                    )
                )
            instances.append(
                ModuleInstance(
                    iid=iid,
                    name=name,
                    module_name=inst["module"] or "",
                    module=module,
                    span=_make_span(inst["span"]) if inst["span"] else None,
                    substitutions=tuple(substitutions),
                    owner_uid=owner.uid if owner is not None else None,
                )
            )
            # An instantiation is an authoritative dependency edge.
            source_name = file_to_module.get(owner_module, owner_module)
            if source_name and inst["module"] and (source_name, inst["module"]) not in seen_edges:
                seen_edges.add((source_name, inst["module"]))
                extends.append(
                    ExtendsEdge(
                        source=source_name,
                        target=inst["module"],
                        provenance="instance",
                        span=_make_span(inst["span"]) if inst["span"] else None,
                    )
                )

        # --- proof outlines ------------------------------------------------
        node_by_uid = {e.uid: e for e in self.entries if e.kind == "TheoremNode" and e.uid is not None}
        def_by_uid = {e.uid: e for e in self.entries if e.kind == "TheoremDefNode" and e.uid is not None}
        builtin_name = {e.uid: e.uniquename for e in self.entries if e.kind == "BuiltInKind" and e.uid is not None}
        nodes_by_def_uid = {e.def_uid: e for e in self.entries if e.kind == "TheoremNode" and e.def_uid is not None}

        def fact_ref(ref: dict[str, Any]) -> FactRef:
            target = by_uid.get(ref["uid"]) if ref["uid"] is not None else None
            name = (target.uniquename or "") if target is not None else ""
            if target is None:
                kind = "unknown"
            elif target.kind == "BuiltInKind":
                kind = "builtin"
            elif target.kind == "TheoremDefNode":
                kind = "step" if (target.uniquename and STEP_NAME_RE.match(target.uniquename)) else "theorem"
            else:
                kind = "definition"
            return FactRef(
                uid=ref["uid"],
                name=name,
                operator_tag=ref["tag"],
                kind=kind,
                span=_make_span(ref["span"]) if ref["span"] else None,
            )

        def def_refs(refs: list[dict[str, Any]]) -> tuple[DefRef, ...]:
            out: list[DefRef] = []
            for d in refs:
                target = by_uid.get(d["uid"]) if d["uid"] is not None else None
                out.append(
                    DefRef(
                        uid=d["uid"],
                        name=(target.uniquename or "") if target is not None else "",
                        ref_tag=d["tag"],
                        clause_span=_make_span(d["span"]) if d["span"] else None,
                        span=_make_span(d["token"]) if d.get("token") else None,
                        occurrence=d["occurrence"],
                    )
                )
            return tuple(out)

        proofs: list[ProofOutline] = []
        for entry in self.entries:
            if entry.kind != "TheoremNode" or entry.uid is None:
                continue
            def_rec = def_by_uid.get(entry.def_uid) if entry.def_uid is not None else None
            def_name = def_rec.uniquename if def_rec is not None and def_rec.uniquename else ""
            is_step_def = bool(def_name and STEP_NAME_RE.match(def_name))
            if not entry.step_uids and not any(d["role"] == "directive" for d in entry.defs) and (
                is_step_def or unnamed.get(entry.uid) == SymbolKind.PROOF_STEP
            ):
                continue  # a plain proof step, not a root
            steps: list[ProofStep] = []
            for step_uid in entry.step_uids:
                step_node = node_by_uid.get(step_uid)
                if step_node is None:
                    continue
                step_def = def_by_uid.get(step_node.def_uid) if step_node.def_uid is not None else None
                step_name = (step_def.uniquename if step_def is not None and step_def.uniquename else "") or f"#{step_uid}"
                match = STEP_NAME_RE.match(step_name)
                body = step_def or step_node
                is_qed = any(builtin_name.get(q) == QED_BUILTIN for q in body.qed_uids)
                steps.append(
                    ProofStep(
                        node_uid=step_uid,
                        def_uid=step_node.def_uid or "",
                        name=step_name,
                        level=int(match.group(1)) if match else None,
                        is_qed=is_qed,
                        span=_make_span(step_node.span) if step_node.span else None,
                        facts=tuple(fact_ref(f) for f in step_node.facts),
                        defs=def_refs([d for d in step_node.defs if d["role"] != "directive"]),
                        only=tuple(step_node.only_uids),
                        by_only=step_node.by_only,
                    )
                )
            proofs.append(
                ProofOutline(
                    theorem_uid=entry.uid,
                    theorem_sid=sid_of.get(entry.def_uid, entry_sid(entry)),
                    steps=tuple(steps),
                    root_by_facts=tuple(fact_ref(f) for f in entry.facts),
                    root_by_defs=def_refs([d for d in entry.defs if d["role"] != "directive"]),
                    directives=def_refs([d for d in entry.defs if d["role"] == "directive"]),
                    has_proof_block=bool(entry.step_uids),
                    root_by_only=entry.by_only,
                )
            )

        # --- diagnostics ----------------------------------------------------
        diagnostics: list[Diagnostic] = []
        if any(entry.defs for entry in self.entries):
            diagnostics.append(Diagnostic(
                code=DiagnosticCode.PROOF_DEF_LOCATION_UNAVAILABLE,
                severity=Severity.INFO,
                message="SANY provides DEF targets and their enclosing BY clause, but omits individual DEF occurrence locations",
            ))
        for ref in dangling[:MAX_DIAGNOSTIC_SAMPLES]:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.UNRESOLVED_REFERENCE,
                    severity=Severity.WARNING,
                    message=f"{ref['tag']} targets UID {ref['uid']}, which is absent from the graph",
                    span=_make_span(ref["span"]) if ref["span"] else None,
                )
            )
        if len(dangling) > MAX_DIAGNOSTIC_SAMPLES:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.UNRESOLVED_REFERENCE,
                    severity=Severity.WARNING,
                    message=f"... and {len(dangling) - MAX_DIAGNOSTIC_SAMPLES} more dangling reference(s)",
                )
            )
        if body_dangling_refs:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.UNRESOLVED_REFERENCE,
                    severity=Severity.WARNING,
                    message=(
                        f"{body_dangling_refs} body reference(s) target {body_dangling_uids} "
                        "uid(s) absent from the graph (aggregate; not individually sampled)"
                    ),
                )
            )
        if self._body_dropped:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.BODY_REFERENCES_DROPPED,
                    severity=Severity.WARNING,
                    message=(
                        f"{self._body_dropped} body reference(s) exceeded "
                        f"max_body_references={self._body_cap} and were not retained; "
                        "pass body_ref_sink to stream them instead of dropping"
                    ),
                )
            )
        if self.missing_location:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.MISSING_LOCATION,
                    severity=Severity.INFO,
                    message=f"{self.missing_location} entry/entries carry no location; spans unavailable",
                )
            )
        if self.anonymous_params:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.ANONYMOUS_PARAMETER,
                    severity=Severity.INFO,
                    message=(
                        f"{self.anonymous_params} FormalParamNode(s) have no location/uniquename "
                        "(SANY anonymous parameters); they are identified by uid only"
                    ),
                )
            )
        orphan_defs = [
            e
            for e in def_by_uid.values()
            if e.uniquename and STEP_NAME_RE.match(e.uniquename) and e.uid not in nodes_by_def_uid
        ]
        for entry in orphan_defs[:MAX_DIAGNOSTIC_SAMPLES]:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.PROOF_DEF_WITHOUT_NODE,
                    severity=Severity.WARNING,
                    message=(
                        f"TheoremDefNode {entry.uniquename} (UID {entry.uid}) has no TheoremNode; "
                        "its step is unreachable from any proof step list"
                    ),
                    span=_make_span(entry.span) if entry.span else None,
                )
            )
        if len(orphan_defs) > MAX_DIAGNOSTIC_SAMPLES:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.PROOF_DEF_WITHOUT_NODE,
                    severity=Severity.WARNING,
                    message=f"... and {len(orphan_defs) - MAX_DIAGNOSTIC_SAMPLES} more",
                )
            )

        stats = {
            "entries": len(self.entries),
            "xml_bytes": xml_bytes,
            "parse_seconds": parse_seconds,
            "kind_counts": dict(self.kind_counts),
            "anonymous_params": self.anonymous_params,
            "missing_location": self.missing_location,
            "dangling_refs": len(dangling),
            "symbols": len(symbols),
            "references": len(references),
            "body_references": self._body_total,
            "body_references_inline": len(self._body_kept),
            "body_references_streamed": self._body_total if self._body_ref_sink is not None else 0,
            "body_references_dropped": self._body_dropped,
            "body_dangling_references": body_dangling_refs,
            "instances": len(instances),
            "proofs": len(proofs),
        }
        return AnalysisResult(
            root_module=self.root_module,
            modules=tuple(modules),
            symbols=tuple(symbols),
            references=tuple(references),
            instances=tuple(instances),
            proofs=tuple(proofs),
            extends=tuple(extends),
            diagnostics=tuple(diagnostics),
            stats=stats,
            dropped_uses=tuple(sorted(self.dropped_uses)),
        )


class _Walker(_Records):
    """Expat state machine turning the flat export into entry records."""

    def __init__(
        self,
        *,
        body_ref_sink: Callable[[BodyRef], None] | None = None,
        max_body_references: int = DEFAULT_MAX_BODY_REFERENCES,
        strict: bool = False,
    ) -> None:
        super().__init__(body_ref_sink=body_ref_sink, max_body_references=max_body_references)
        self.strict = strict
        self.context_count = 0
        self._parser = xml.parsers.expat.ParserCreate()
        self._parser.StartElementHandler = self._start
        self._parser.EndElementHandler = self._end
        self._parser.CharacterDataHandler = self._chars
        self._parser.StartDoctypeDeclHandler = self._reject_doctype
        self._stack: list[str] = []
        #: Parallel to ``_stack``: nearest enclosing node span at each depth.
        self._spans: list[dict[str, Any] | None] = []
        self._texts: list[list[str] | None] = []
        self._loc: dict[str, Any] = {}
        self._loc_mode = ""
        self._pending_uid: str | None = None
        self._entry: _EntryRec | None = None
        self._entry_depth = -1
        self._inst_stack: list[dict[str, Any]] = []

    @staticmethod
    def _reject_doctype(*args: object) -> None:
        raise ValueError("SANY XML must not contain a document type declaration")

    # -- expat handlers -------------------------------------------------
    def _start(self, name: str, attrs: dict[str, str]) -> None:
        depth = len(self._stack)
        self._stack.append(name)
        self._spans.append(None)
        self._texts.append([] if name in TEXT_TAGS else None)
        if depth == 0 and name != "modules":
            raise ValueError("Expected SANY XML modules document")
        if self.strict and name not in XML_TAGS:
            raise ValueError(f"Unsupported SANY XML element {name}")
        if name == "context" and depth == 1:
            self.context_count += 1
        if name == "entry":
            if self._stack[:-1] != ["modules", "context"]:
                raise ValueError("Unexpected SANY XML entry")
            self._entry = _EntryRec()
            self._entry_depth = depth
        elif name == "location":
            self._loc = {}
            self._loc_mode = ""
        elif name == "line":
            self._loc_mode = "line"
        elif name == "column":
            self._loc_mode = "column"
        elif name == "InstanceNode":
            self._inst_stack.append({"depth": depth, "uniquename": None, "module": None, "span": None, "substs": [], "cur": None, "owner": None})
        elif name == "Subst" and self._inst_stack:
            subst: dict[str, Any] = {"formal": None, "value_refs": [], "value_literals": [], "value_span": None, "depth": depth}
            self._inst_stack[-1]["substs"].append(subst)
            self._inst_stack[-1]["cur"] = subst
        if self._entry is not None and depth == self._entry_depth + 1 and name != "UID":
            if self._entry.kind is not None:
                raise ValueError("SANY XML entry contains multiple kinds")
            self._entry.kind = name

    def _chars(self, data: str) -> None:
        depth = len(self._stack) - 1
        buf = self._texts[depth] if 0 <= depth < len(self._texts) else None
        if buf is not None:
            buf.append(data)

    def _text_at(self, depth: int) -> str:
        buf = self._texts[depth] if 0 <= depth < len(self._texts) else None
        return "".join(buf) if buf else ""

    def _end(self, name: str) -> None:
        depth = len(self._stack) - 1
        text = self._text_at(depth)
        self._stack.pop()
        self._spans.pop()
        self._texts.pop()
        if name == "UID":
            self._handle_uid(text, depth)
        elif name == "location":
            self._handle_location(depth)
        elif name == "filename":
            self._loc["filename"] = text
        elif name in ("begin", "end"):
            suffix = "b" if name == "begin" else "e"
            if self._loc_mode == "line":
                self._loc[f"l{suffix}"] = int(text or 0)
            elif self._loc_mode == "column":
                self._loc[f"c{suffix}"] = int(text or 0)
        elif name == "level":
            if self._entry is not None and self._entry.level is None:
                self._entry.level = int(text or 0)
        elif name == "uniquename":
            if self._inst_stack:
                self._inst_stack[-1]["uniquename"] = text
            elif self._entry is not None:
                self._entry.uniquename = text
        elif name == "module":
            if self._inst_stack:
                self._inst_stack[-1]["module"] = text
        elif name == "arity":
            if self._entry is not None and self._entry.arity is None:
                self._entry.arity = int(text or 0)
        elif name == "kind":
            if self._entry is not None:
                self._entry.kind_code = int(text or 0)
        elif name == "RootModule":
            if self.strict and (self.root_module or self._stack != ["modules"] or not text):
                raise ValueError("Invalid SANY XML RootModule")
            self.root_module = text
        elif name == "only" and self._entry is not None and self._stack[-1] == "by":
            self._entry.by_only = True
        elif name == "IntValue" and self._inst_stack and self._inst_stack[-1]["cur"] is not None:
            self._inst_stack[-1]["cur"]["value_literals"].append(text)
        elif name.endswith("Ref"):
            self._handle_ref(name, depth)
        elif name == "InstanceNode":
            self._close_instance(depth)
        elif name == "Subst":
            if self._inst_stack:
                self._inst_stack[-1]["cur"] = None
        elif name == "entry":
            self._finalize_entry()

    def _handle_uid(self, text: str, depth: int) -> None:
        parent = self._stack[-1] if self._stack else ""
        if parent.endswith("Ref"):
            self._pending_uid = text
        elif parent == "entry" and self._entry is not None and self._entry.uid is None:
            self._entry.uid = text

    def _handle_location(self, depth: int) -> None:
        if "filename" in self._loc:
            span = dict(self._loc)
            parent_depth = depth - 1
            if parent_depth >= 0:
                self._spans[parent_depth] = span
            if self._inst_stack and self._inst_stack[-1]["cur"] is not None:
                subst = self._inst_stack[-1]["cur"]
                if parent_depth == subst["depth"] + 1:
                    subst["value_span"] = span
            if self._inst_stack and parent_depth >= self._inst_stack[-1]["depth"] and self._inst_stack[-1]["span"] is None:
                # First-wins: the InstanceNode's own location precedes nested ones.
                self._inst_stack[-1]["span"] = span
            elif (
                self._entry is not None
                and not self._inst_stack
                and parent_depth == self._entry_depth + 1
                and self._entry.span is None
            ):
                # The entry's kind element owns the entry-level span; nested
                # locations (bodies, by-clauses) must not overwrite it.
                self._entry.span = span
        self._loc = {}
        self._loc_mode = ""

    def _nearest_span(self, depth: int) -> dict[str, Any] | None:
        for d in range(min(depth, len(self._spans) - 1), -1, -1):
            span = self._spans[d]
            if span is not None:
                return span
        return None

    # -- reference classification ---------------------------------------
    @staticmethod
    def _classify(path: list[str], tag: str) -> RefKind:
        """Classify a reference by its position in the enclosing tree.

        ``path`` is the stack of open element names *excluding* the ref
        element itself (its parent is ``path[-1]``).
        """
        if "by" in path:
            if "facts" in path:
                return RefKind.PROOF_FACT
            if "defs" in path:
                return RefKind.PROOF_DEF
            if "only" in path:
                return RefKind.PROOF_ONLY
        if path and path[-1] == "steps":
            return RefKind.PROOF_STEP_ORDER
        if path and path[-1] == "definition":
            # TheoremNode.definition -> TheoremDefRef, or
            # AssumeNode.definition -> AssumeDefRef (a *use* of an ASSUME).
            if tag == "TheoremDefRef":
                return RefKind.THEOREM_DEFINITION
            if tag == "AssumeDefRef":
                return RefKind.ASSUMPTION_USE
            return RefKind.REFERENCE
        if "assumes" in path:
            return RefKind.THEOREM_ASSUMPTION
        if "prove" in path:
            return RefKind.THEOREM_CONCLUSION
        if "substs" in path:
            if tag == "OpDeclNodeRef" and path and path[-1] == "Subst":
                return RefKind.INSTANCE_FORMAL
            return RefKind.INSTANCE_VALUE
        if path and path[-1] == "ModuleNode":
            return RefKind.MODULE_EXPORT
        return RefKind.REFERENCE

    @staticmethod
    def _reference_role(path: list[str]) -> str:
        if path[-1] in {"leibnizparam", "params", "opDefs", "bound", "unbound"}:
            return "declaration"
        if path[-1] in {"instFrom", "instTo"}:
            return "metadata"
        return "use"

    def _handle_ref(self, tag: str, depth: int) -> None:
        path = self._stack  # ref element already popped; parent is path[-1]
        uid = self._pending_uid
        self._pending_uid = None
        rk = self._classify(path, tag)
        if self._inst_stack and depth > self._inst_stack[-1]["depth"]:
            # Structural capture inside an InstanceNode's WITH substitutions.
            inst = self._inst_stack[-1]
            cur = inst["cur"]
            if cur is not None and uid:
                rec = {
                    "tag": tag,
                    "uid": uid,
                    "span": self._nearest_span(depth),
                    "refkind": rk,
                }
                if rk == RefKind.INSTANCE_FORMAL:
                    cur["formal"] = rec
                elif rk == RefKind.INSTANCE_VALUE:
                    cur["value_refs"].append(rec)
            return
        entry = self._entry
        if entry is None or uid is None:
            return
        if tag == "BuiltInKindRef" and len(path) >= 3 and path[-3] == "TheoremDefNode":
            # Candidate QED marker: the def body's operator is $Qed.  The ref
            # itself is a body reference (recorded below), but its uid feeds
            # the step's qed detection, so note it before the tier split.
            entry.qed_uids.append(uid)
        role = "directive" if rk == RefKind.PROOF_DEF and ("use" in path or "hide" in path) else self._reference_role(path)
        self.add_ref(entry, tag, uid, rk, self._nearest_span(depth), role)

    def _close_instance(self, depth: int) -> None:
        inst = self._inst_stack.pop()
        if self._entry is not None:
            inst["owner"] = self._entry
            self._entry.instances.append(inst)
        self.instances.append(inst)

    def _finalize_entry(self) -> None:
        entry = self._entry
        self._entry = None
        if entry is None:
            return
        if self.strict and (not entry.uid or not entry.uid.isdecimal() or not entry.kind):
            raise ValueError("SANY XML entry has no valid UID or kind")
        self.add_entry(entry)


def _graph_span(value: str) -> dict[str, Any] | None:
    if not value:
        return None
    filename, *coords = value.rsplit(":", 4)
    lb, cb, le, ce = map(int, coords)
    if not filename or min(lb, cb, le, ce) < 1 or (le, ce) < (lb, cb):
        raise ValueError("Invalid SANY graph location")
    return {"filename": filename, "lb": lb, "cb": cb, "le": le, "ce": ce}


_STRUCTURAL_KINDS = {
    RefKind.MODULE_EXPORT: ("ModuleNode", SYMBOL_KINDS),
    RefKind.THEOREM_DEFINITION: ("TheoremNode", {"TheoremDefNode"}),
    RefKind.ASSUMPTION_USE: ("AssumeNode", {"AssumeDef"}),
}


def read_graph(path: Path, max_body_references: int = DEFAULT_MAX_BODY_REFERENCES) -> AnalysisResult:
    """Read the helper's versioned TSV stream. Reject truncated or inconsistent graphs."""
    started = time.monotonic()
    records = _Records(max_body_references=max_body_references)
    entries: dict[str, _EntryRec] = {}
    scanned: set[str] = set()
    structural: list[StructuralFact] = []
    wrappers: dict[str, list[SourceSpan]] = {}
    warnings = []
    instance = None
    subst = None
    with path.open(encoding="utf-8") as stream:
        version, records.root_module = stream.readline().rstrip("\n").split("\t")
        if version not in {"sany-graph-1", "sany-graph-2", "sany-graph-3", "sany-graph-4"} or not records.root_module:
            raise ValueError("Unsupported SANY graph header")
        for count, line in enumerate(stream, 1):
            op, *fields = line.rstrip("\n").split("\t")
            if op == "end":
                if fields != [str(count)] or stream.read(1):
                    raise ValueError("Invalid SANY graph footer")
                break
            if op == "entry":
                uid, kind, name, arity, level, code, span = fields
                if not uid.isdecimal() or uid in entries:
                    raise ValueError("Invalid SANY graph UID")
                entry = _EntryRec(uid, kind, int(level), name, int(arity), int(code), _graph_span(span))
                entries[uid] = entry
                records.add_entry(entry)
            elif op == "body" and version in {"sany-graph-3", "sany-graph-4"}:
                uid, = fields
                if uid not in entries or uid in scanned:
                    raise ValueError("Invalid SANY body marker")
                scanned.add(uid)
            elif op == "wrapper" and version in {"sany-graph-3", "sany-graph-4"}:
                uid, location = fields
                site = _graph_span(location)
                if not entries[uid].origin_uid or not site:
                    raise ValueError("Invalid SANY substitution wrapper")
                wrappers.setdefault(uid, []).append(_make_span(site))
            elif op == "origin" and version != "sany-graph-1":
                uid, origin = fields
                if not origin.isdecimal() or origin == uid or entries[uid].origin_uid is not None:
                    raise ValueError("Invalid SANY origin")
                entries[uid].origin_uid = origin
            elif op == "struct" and version == "sany-graph-4":
                owner, target, relation, span = fields
                entry = entries[owner]
                kind = RefKind(relation)
                expected = _STRUCTURAL_KINDS.get(kind)
                if (not expected or entry.kind != expected[0] or target not in entries
                        or entries[target].kind not in expected[1]):
                    raise ValueError("Invalid SANY structural fact")
                if kind == RefKind.MODULE_EXPORT:
                    entry.exports.append(target)
                elif entry.def_uid is not None:
                    raise ValueError("Duplicate SANY definition")
                else:
                    entry.def_uid = target
                site = _graph_span(span)
                structural.append(StructuralFact(owner, target, kind, _make_span(site) if site else None))
            elif op == "ref":
                if version != "sany-graph-1":
                    owner, target, relation, role, span, token = fields
                else:
                    owner, target, relation, role, span = fields
                    token = ""
                entry = entries[owner]
                kind = RefKind(relation)
                if version == "sany-graph-4" and kind in _STRUCTURAL_KINDS:
                    raise ValueError("Expected SANY structural fact")
                target_kind = entries[target].kind
                tag = "TheoremDefRef" if target_kind == "TheoremDefNode" else target_kind + "Ref"
                if kind == RefKind.INSTANCE_VALUE:
                    if subst is None or instance["owner"] is not entry:
                        raise ValueError("Unowned SANY substitution value")
                    subst["value_refs"].append({"uid": target, "tag": tag, "refkind": kind, "span": _graph_span(span)})
                else:
                    records.add_ref(entry, tag, target, kind, _graph_span(span), role, _graph_span(token))
            elif op == "only":
                owner, = fields
                entries[owner].by_only = True
            elif op == "qed":
                owner, target = fields
                entries[owner].qed_uids.append(target)
            elif op == "instance":
                owner, name, module, span = fields
                instance = {"owner": entries[owner], "uniquename": name, "module": module,
                            "span": _graph_span(span), "substs": []}
                records.instances.append(instance)
                subst = None
            elif op == "subst":
                formal, span, implicit = fields
                if instance is None or formal not in entries or implicit not in {"true", "false"}:
                    raise ValueError("Invalid SANY substitution")
                subst = {"formal": {"uid": formal}, "value_span": _graph_span(span), "defaulted": implicit == "true",
                         "value_refs": [], "value_literals": []}
                instance["substs"].append(subst)
            elif op == "literal" and subst is not None:
                value, = fields
                subst["value_literals"].append(value)
            elif op == "warning":
                message, = fields
                warnings.append(Diagnostic(DiagnosticCode.SANY_WARNING, Severity.WARNING,
                                           base64.b64decode(message, validate=True).decode("utf-8")))
            else:
                raise ValueError(f"Unknown SANY graph record {op}")
        else:
            raise ValueError("Incomplete SANY graph")
    result = records._build(standard_names=frozenset(), xml_bytes=0, parse_seconds=time.monotonic() - started,
                            include_unnamed=True)
    if version in {"sany-graph-3", "sany-graph-4"} and not any(m.is_root and m.uid in scanned for m in result.modules):
        raise ValueError("Missing SANY root scan marker")
    return replace(result, diagnostics=(*result.diagnostics, *warnings),
                   scanned_owners=tuple(sorted(scanned)) if version in {"sany-graph-3", "sany-graph-4"} else None,
                   structural_facts=tuple(structural),
                   instance_wrappers={uid: tuple(sites) for uid, sites in wrappers.items()})


def walk_xml(
    xml_path: str | Path,
    *,
    standard_names: frozenset[str] = frozenset(),
    xml_bytes: int | None = None,
    body_ref_sink: Callable[[BodyRef], None] | None = None,
    max_body_references: int = DEFAULT_MAX_BODY_REFERENCES,
    strict: bool = False,
) -> AnalysisResult:
    """Stream-parse a SANY ``XMLExporter`` file into an :class:`AnalysisResult`.

    Memory stays flat in the number of *entries* and *structural* references
    (module exports, proof justifications, instance substitutions, theorem
    parts), not in the size of the expression trees, so multi-gigabyte
    exports are feasible.  Generic body references -- the millions of
    operator occurrences that dominate a large export -- are tier-2 data:

    * with ``body_ref_sink``, every body reference is handed to the callable
      as a :class:`BodyRef` and not retained (the index layer streams them
      into SQLite and owns target resolution);
    * without one, up to ``max_body_references`` are retained inline -- so
      small specs keep a complete ``AnalysisResult.references`` -- and the
      remainder is dropped with a ``body_references_dropped`` diagnostic.
    """
    path = Path(xml_path)
    if xml_bytes is None:
        xml_bytes = path.stat().st_size
    walker = _Walker(body_ref_sink=body_ref_sink, max_body_references=max_body_references, strict=strict)
    started = time.monotonic()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_BYTES)
            if not chunk:
                break
            walker._parser.Parse(chunk, False)
        walker._parser.Parse(b"", True)
    if strict and walker.context_count != 1:
        raise ValueError("Expected a single SANY XML context")
    parse_seconds = round(time.monotonic() - started, 3)
    return walker._build(standard_names=standard_names, xml_bytes=xml_bytes, parse_seconds=parse_seconds)

@dataclass(frozen=True, slots=True)
class _Source:
    path: str
    text: str
    digest: str | None
    lines: tuple[str, ...] = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "lines", tuple(self.text.expandtabs(8).splitlines()))

    def excerpt(self, span: SourceSpan) -> str:
        # SANY uses visual columns with tab stops of eight.
        selected = list(self.lines[span.start_line - 1:span.end_line])
        if not selected:
            return ""
        if len(selected) == 1:
            return selected[0][span.start_column - 1:span.end_column - 1]
        selected[0] = selected[0][span.start_column - 1:]
        selected[-1] = selected[-1][:span.end_column - 1]
        return "\n".join(selected)


def _tokens(text: str, *, include_comments: bool = False):
    """Yield source tokens with positions, optionally retaining comments."""
    token = re.compile(r'\(\*|\*\)|\\\*[^\n]*|"(?:\\.|[^"\\])*"|[A-Za-z_][A-Za-z_0-9]*|-{4,}|[^\s]')
    comment = re.compile(r"\(\*|\*\)")
    text = text.expandtabs(8)
    line_offsets = [0, *(m.end() for m in re.finditer(r"\n", text))]
    offset = 0
    while match := token.search(text, offset):
        value = match.group()
        offset = match.end()
        if value == "(*":
            depth = 1
            while depth and (end := comment.search(text, offset)):
                offset = end.end()
                depth += 1 if end.group() == "(*" else -1
            if depth:
                return
            if not include_comments:
                continue
            value = text[match.start():offset]
        elif value.startswith('"') or (value.startswith("\\*") and not include_comments):
            continue
        line = bisect_right(line_offsets, match.start())
        column = match.start() - line_offsets[line - 1] + 1
        yield value, line, column


def _source_comments(text: str) -> str:
    return "\n".join(
        token for token, _, _ in _tokens(text, include_comments=True) if token.startswith(("(*", "\\*"))
    )


def _module_header(source: _Source, module: str, start_line: int):
    """Locate the module header and its direct EXTENDS targets in verified source."""
    tokens = iter(_tokens(source.text))
    first = next((token for token in tokens if token[1] >= start_line), None)
    keyword, name, delimiter = (next(tokens, None) for _ in range(3))
    if (
        not first or not first[0].startswith("----")
        or not keyword or keyword[0] != "MODULE"
        or not name or name[0] != module
        or not delimiter or not delimiter[0].startswith("----")
    ):
        return None

    def span(token):
        value, line, column = token
        return SourceSpan(source.path, line, column, line, column + len(value))

    extends = []
    keyword = next(tokens, None)
    if keyword and keyword[0] == "EXTENDS":
        while target := next(tokens, None):
            extends.append((target[0], span(target)))
            comma = next(tokens, None)
            if comma is None or comma[0] != ",":
                break
    return span(name), extends


def _prefix_span(source: _Source, span: SourceSpan, name: str) -> SourceSpan | None:
    """Refine an application span only when its opening token matches the resolved name."""
    if not re.fullmatch(r"(?:<\d+>)?[A-Za-z_0-9]+(?:![A-Za-z_0-9]+)*", name):
        return None
    text = source.excerpt(span)
    if not re.match(re.escape(name) + r"(?![A-Za-z_0-9!])", text):
        return None
    return SourceSpan(source.path, span.start_line, span.start_column, span.start_line, span.start_column + len(name))


_OPERATOR_SPELLINGS = {
    r"\land": {"/\\", r"\land"}, r"\lor": {r"\/", r"\lor"}, r"\lnot": {"~", r"\neg", r"\lnot"},
    r"\equiv": {"<=>", r"\equiv"}, "/=": {"#", "/="}, r"\union": {r"\cup", r"\union"},
    r"\intersect": {r"\cap", r"\intersect"}, "$FcnApply": {"["}, "$RcdSelect": {"."},
    "$BoundedForall": {r"\A", r"\forall"}, "$UnboundedForall": {r"\A", r"\forall"},
    "$BoundedExists": {r"\E", r"\exists"}, "$UnboundedExists": {r"\E", r"\exists"},
    "$IfThenElse": {"IF"},
}


def _within(outer: SourceSpan, inner: SourceSpan) -> bool:
    return (outer.path == inner.path
            and (outer.start_line, outer.start_column) <= (inner.start_line, inner.start_column)
            and (inner.end_line, inner.end_column) <= (outer.end_line, outer.end_column))


def _operator_token(source: _Source, ref: Reference) -> SourceSpan | None:
    """Check the helper's immediate operator site against the staged file and binding."""
    site = ref.token_span
    if not site or not ref.span or not _within(ref.span, site) or site.start_line != site.end_line:
        return None
    if site.start_line > len(source.lines) or site.end_column > len(source.lines[site.start_line - 1]) + 1:
        return None
    spelling = source.lines[site.start_line - 1][site.start_column - 1:site.end_column - 1]
    if spelling in _OPERATOR_SPELLINGS.get(ref.target_name, ()) or spelling == ref.target_name:
        return replace(site, path=source.path)
    if "!" in ref.target_name and spelling == ref.target_name.rsplit("!", 1)[1]:
        # The prefix may have arguments, e.g. SF(object)!SemTakeAt(call,entry).
        prefix = source.lines[site.start_line - 1][:site.start_column - 1]
        if prefix.rstrip().endswith("!"):
            return replace(site, path=source.path)
    return None


def _def_spans(source: _Source, definitions: list[DefRef]) -> list[SourceSpan]:
    """Match the whole ordered DEF list, including duplicates, or retain the clause only."""
    clause = definitions[0].clause_span
    if clause is None:
        return []
    tokens = iter(_tokens(source.excerpt(clause)))
    if not any(value == "DEF" for value, _, _ in tokens):
        return []
    entries = [[]]
    for token in tokens:
        if token[0] == ",":
            entries.append([])
        else:
            entries[-1].append(token)
    if len(entries) != len(definitions):
        return []

    def position(token):
        _, line, column = token
        return clause.start_line + line - 1, column + (clause.start_column - 1 if line == 1 else 0)

    spans = []
    for entry, definition in zip(entries, definitions, strict=True):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(?:![A-Za-z_0-9]+)*", definition.name):
            return []
        if [token[0] for token in entry] != re.split(r"(!)", definition.name):
            return []
        first, last = entry[0], entry[-1]
        start_line, start_column = position(first)
        end_line, end_column = position(last)
        span = SourceSpan(clause.path, start_line, start_column, end_line, end_column + len(last[0]))
        if not _within(clause, span) or (definition.span and definition.span != span):
            return []
        spans.append(replace(span, path=source.path))
    return spans


def _index_def_spans(
    proofs: tuple[ProofOutline, ...], aliases: dict[str, str], sources: dict[str, _Source],
) -> dict[tuple[str, int], SourceSpan]:
    """Match each clause as a unit for both EXPANDS edges and proof outlines."""
    # _Records.add_ref numbers DEF references across the owning entry, not per clause.
    # The owner and occurrence therefore identify a token even across USE and HIDE.
    def_spans: dict[tuple[str, int], SourceSpan] = {}
    clauses: dict[tuple[str, SourceSpan], dict[int, DefRef]] = {}
    for proof in proofs:
        groups = [(aliases.get(proof.theorem_uid, proof.theorem_uid), proof.root_by_defs + proof.directives)]
        groups.extend((step.def_uid or step.node_uid, step.defs) for step in proof.steps)
        for uid, definitions in groups:
            for definition in definitions:
                clause = definition.clause_span
                if clause and clause.path in sources and definition.occurrence is not None:
                    clauses.setdefault((uid, clause), {})[definition.occurrence] = definition
    for (uid, clause), occurrences in clauses.items():
        ordered = sorted(occurrences)
        spans = _def_spans(sources[clause.path], [occurrences[i] for i in ordered])
        for occurrence, span in zip(ordered, spans):
            def_spans[(uid, occurrence)] = span

    return def_spans


class SanyAdapter:
    """Analyse a captured context with the explicitly approved SANY frontend."""

    analysis_version = 2

    def __init__(self, config: WorkspaceConfig, *, max_body_references: int = DEFAULT_MAX_BODY_REFERENCES,
                 heap_mib: int | None = None, profile_dir: Path | None = None):
        self.config = validate_config(config)
        self.profile_dir = profile_dir
        self.max_body_references = max_body_references
        self.heap_mib = config.execution_limits.memory_mib if heap_mib is None else heap_mib
        if not 0 < self.heap_mib <= config.execution_limits.memory_mib:
            raise ValueError("SANY heap must be within the approved memory limit")

    def analyse(self, context: ResolutionContext, snapshot: Snapshot) -> AnalysisBatch:
        """Validate independently supplied inputs before running the frontend."""
        return self._analyse(context, snapshot, validate=True)

    def prepare(
        self, workspace: WorkspaceConfig, contexts: tuple[ResolutionContext, ...], snapshot: Snapshot,
    ) -> Callable[[ResolutionContext], AnalysisBatch]:
        """Use the index's validated capture until its final publication check."""
        if workspace != self.config or workspace_identity(workspace) != (snapshot.workspace_id, snapshot.config_digest):
            raise ValueError("Analysis snapshot belongs to a different workspace configuration")
        return partial(self._analyse_prepared, frozenset(contexts), snapshot)

    def _analyse_prepared(self, approved: frozenset[ResolutionContext], snapshot: Snapshot,
                          context: ResolutionContext) -> AnalysisBatch:
        if context not in approved:
            raise ValueError("Unexpected resolution context for captured workspace")
        return self._analyse(context, snapshot, validate=False)

    def _analyse(self, context: ResolutionContext, snapshot: Snapshot, *, validate: bool) -> AnalysisBatch:
        candidates: dict[str, StagedSource] = {}

        def failure(code: str, message: str, completeness: Completeness = Completeness.UNAVAILABLE):
            return AnalysisBatch(
                context_id=context.id,
                snapshot_id=snapshot.id,
                diagnostics=(Diagnostic(code, Severity.ERROR, message),),
                completeness=completeness,
                coverage_details=CoverageDetails(completeness, completeness, completeness),
                analysis_version=self.analysis_version,
                input_digests=tuple(sorted(
                    (source.path, source.digest) for source in candidates.values() if source.digest is not None
                )),
            )

        config = self.config
        java, jar = config.toolchain.java, config.toolchain.tla2tools_jar
        if not config.execution_limits.enabled or java is None or jar is None:
            return failure(DiagnosticCode.FRONTEND_UNAVAILABLE, "SANY execution or its toolchain is not enabled")
        try:
            if validate:
                contexts, current = capture_workspace(config)
                if context not in contexts or current != snapshot:
                    return failure("snapshot_mismatch", "Resolution context or source snapshot no longer matches the workspace")
            config.state_dir.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix="sany-", dir=config.state_dir) as directory:
                work = Path(directory)
                stage_start = time.monotonic()
                candidates = stage_sources(config, context, snapshot, work)
                source_seconds = time.monotonic() - stage_start
                root = work / Path(context.root_module).name
                tc = Toolchain(
                    str(java), jar,
                    java_opts=(f"-Xmx{self.heap_mib}m", f"-Djava.io.tmpdir={work}"),
                    timeout_s=config.execution_limits.timeout_seconds,
                )
                env = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
                started = time.monotonic()
                helper = config.toolchain.sany_helper
                graph = work / "graph.tsv"
                if helper:
                    command = [tc.java, *tc.java_opts, "-cp", os.pathsep.join(map(str, (jar, helper))),
                               "tla2sany.semantic.SanyGraph", str(root), str(graph)]
                    if self.profile_dir is not None:
                        command.append(str(work / "timing"))
                else:
                    command = check_command(tc, root, ())
                checked = run_process(tc, command, cwd=work, env=env)
                if checked.status != Status.OK:
                    status = Completeness.PARTIAL if checked.status in {
                        Status.PARSE_ERROR, Status.SEMANTIC_ERROR, Status.MISSING_MODULE
                    } or "Unknown operator" in checked.stdout_tail + checked.stderr_tail else Completeness.UNAVAILABLE
                    return failure(checked.status, checked.stdout_tail + checked.stderr_tail, status)

                decode_start = time.monotonic()
                if helper:
                    result = read_graph(graph, self.max_body_references)
                else:
                    remaining = tc.timeout_s - (time.monotonic() - started)
                    if remaining <= 0:
                        return failure(Status.TIMEOUT, "SANY analysis exceeded its time budget")
                    tc = replace(tc, timeout_s=remaining)
                    xml_path = work / "export.xml"
                    outcome = run_process(tc, analysis_command(tc, root, ()), stdout_path=xml_path, cwd=work, env=env)
                    if outcome.status != Status.OK:
                        return failure(outcome.status, outcome.stderr_tail or "SANY XML export failed")
                    result = walk_xml(xml_path, max_body_references=self.max_body_references, strict=True)
                kinds = set(result.stats["kind_counts"])
                if (
                    result.root_module != root.stem
                    or not any(
                        m.name == result.root_module and m.is_root and m.span and m.module_file == root.stem
                        for m in result.modules
                    )
                    or kinds - SYMBOL_KINDS - {"TheoremNode", "AssumeNode"}
                ):
                    return failure(DiagnosticCode.FRONTEND_UNAVAILABLE, "Unrecognized or incomplete SANY graph")
                converted = time.monotonic()
                batch = _build_batch(result, context, snapshot, candidates, jar)
                if self.profile_dir is not None and helper:
                    timing = work / "timing"
                    if timing.exists():
                        resolution, traversal = map(int, timing.read_text().split())
                        times = {
                            "source_staging": source_seconds,
                            "java_process": decode_start - started,
                            "sany_resolution": resolution / 1e9,
                            "java_traversal": traversal / 1e9,
                            "python_decode": converted - decode_start,
                            "python_conversion": time.monotonic() - converted,
                            "graph_bytes": graph.stat().st_size,
                        }
                        (self.profile_dir / f"{context.id}.json").write_text(json.dumps(times))
                return batch
        except SnapshotInputMismatch as exc:
            return failure("snapshot_mismatch", str(exc))
        except (OSError, ValueError, KeyError, IndexError, xml.parsers.expat.ExpatError) as exc:
            return failure(DiagnosticCode.FRONTEND_UNAVAILABLE, str(exc))

def _instance_path(
    symbol: Symbol, wrappers: tuple[SourceSpan, ...], origin: Symbol, instances: list[ModuleInstance],
    imports: dict[str, set[str]],
) -> tuple[str, ...]:
    """Verify each SANY substitution site against its enclosing module's exports."""
    names = symbol.name.split("!")
    if len(names) != len(wrappers) + 1 or wrappers[0] != symbol.span or names[-1] != origin.name:
        return ()
    module = symbol.module
    path = []
    for name, wrapper in zip(names[:-1], wrappers, strict=True):
        matches = [i for i in instances if i.name == name and i.span == wrapper
                   and i.module in imports.get(module, set()) and i.parent_id and i.module_id]
        if len(matches) != 1:
            return ()
        path.append(matches[0].iid)
        module = matches[0].module_name
    return tuple(path) if origin.module in imports.get(module, set()) else ()


def _build_batch(
    result: AnalysisResult,
    context: ResolutionContext,
    snapshot: Snapshot,
    candidates: dict[str, StagedSource],
    jar: Path,
) -> AnalysisBatch:
    """Convert frontend-local UIDs into a graph for this snapshot and context."""
    diagnostics = list(result.diagnostics)
    sources: dict[str, _Source] = {}
    standard = standard_module_names(jar)
    for module in result.modules:
        filename = module.module_file
        if filename in sources:
            pass
        elif filename in candidates:
            candidate = candidates[filename]
            sources[filename] = _Source(candidate.path, candidate.file.read_text(encoding="utf-8"), candidate.digest)
        elif filename in standard and (text := standard_module_source(jar, filename)) is not None:
            sources[filename] = _Source(f"jar://{filename}.tla", text, None)
        else:
            raise ValueError(f"SANY resolved an unapproved or unmapped module: {filename}")
        if module.name != filename:
            diagnostics.append(Diagnostic(
                DiagnosticCode.COVERAGE_LIMITATION, Severity.WARNING,
                f"Nested module {module.name} has incomplete ownership information",
            ))

    def identity(kind: str, value: str) -> str:
        return semantic_identity(snapshot.id, context.id, kind, value)

    def mapped(span: SourceSpan | None) -> SourceSpan | None:
        if span is None or span.path == BUILTIN_FILE:
            return None
        source = sources.get(span.path)
        if source is None:
            raise ValueError(f"Unmapped SANY source location: {span.path}")
        return replace(span, path=source.path)

    by_uid = {symbol.uid: symbol for symbol in result.symbols}
    ids = {uid: identity("symbol", uid) for uid in by_uid}
    by_sid = {symbol.sid: symbol for symbol in result.symbols}
    aliases = {
        ref.source_uid: ref.target_uid for ref in result.references
        if ref.kind in {RefKind.THEOREM_DEFINITION, RefKind.ASSUMPTION_USE}
    }
    aliases.update({fact.owner_uid: fact.target_uid for fact in result.structural_facts
                    if fact.kind != RefKind.MODULE_EXPORT})
    modules_by_name: dict[str, list[ModuleInfo]] = {}
    for module in result.modules:
        modules_by_name.setdefault(module.name, []).append(module)
    exports = {aliases.get(uid, uid) for module in result.modules for uid in module.export_uids}
    headers = {
        module.uid: _module_header(sources[module.module_file], module.name, module.span.start_line)
        for module in result.modules if module.span is not None
    }
    nested_files = {module.module_file for module in result.modules if module.name != module.module_file}
    def_spans = _index_def_spans(result.proofs, aliases, sources)

    def resolve_module(name: str) -> str | None:
        matches = modules_by_name.get(name, ())
        if len(matches) == 1 and matches[0].name == matches[0].module_file:
            return ids[matches[0].uid]
        return None
    instances = []
    instances_by_span: dict[SourceSpan, list[tuple[str, str]]] = {}
    instance_members = set()
    graph_gaps: set[CoverageGap] = set()
    scanned = {aliases.get(uid, uid) for uid in result.scanned_owners or ()}
    for owner, target, relation in result.dropped_uses:
        kind = EdgeKind.CITES if relation == RefKind.PROOF_FACT else EdgeKind.REFERENCES
        graph_gaps.add(CoverageGap("dropped_reference", ids.get(aliases.get(owner, owner)),
                                   ids.get(aliases.get(target, target)), kind))
    symbols = []
    edges: set[Edge] = set()

    def add(source: str | None, target: str | None, kind: EdgeKind, span=None, detail=None, span_kind=None,
            application_span=None, occurrence=None):
        if source is not None and target is not None:
            edges.add(Edge(source, target, kind, span=span, detail=detail, span_kind=span_kind,
                           application_span=application_span, occurrence=occurrence))

    for ordinal, instance in enumerate(result.instances):
        iid = identity("instance", str(ordinal))
        owner_uid = aliases.get(instance.owner_uid, instance.owner_uid)
        parent = ids.get(owner_uid)
        target = resolve_module(instance.module_name)
        if parent is None or target is None:
            graph_gaps.add(CoverageGap("unverified_instance", parent))
            diagnostics.append(Diagnostic(
                DiagnosticCode.COVERAGE_LIMITATION, Severity.WARNING,
                f"Instance {instance.name} has incomplete module ownership",
            ))
        substitutions = []
        for subst in instance.substitutions:
            value_refs = tuple(replace(
                ref, source_sid=iid, target_sid=ids.get(ref.target_uid), span=mapped(ref.span)
            ) for ref in subst.value_refs)
            formal = ids.get(subst.formal_uid)
            if formal is None or any(ref.target_sid is None for ref in value_refs):
                diagnostics.append(Diagnostic(
                    DiagnosticCode.UNRESOLVED_REFERENCE, Severity.WARNING,
                    f"Unresolved substitution in instance {instance.name}",
                ))
            span = mapped(subst.value_span)
            defaulted = subst.defaulted
            if defaulted is None and subst.value_span is not None:
                defaulted = subst.value_span == instance.span
            expression = (
                subst.formal_name if defaulted
                else sources[subst.value_span.path].excerpt(subst.value_span) if subst.value_span else None
            )
            substitutions.append(replace(
                subst, formal_sid=formal, value_refs=value_refs, value_span=span,
                expression=expression, defaulted=defaulted,
            ))
            add(iid, formal, EdgeKind.SUBSTITUTES, span, expression, "generated" if defaulted else "expression")
            for ref in value_refs:
                add(iid, ref.target_sid, EdgeKind.REFERENCES, ref.span, "substitution_value",
                    "generated" if defaulted else "application")
        span = mapped(instance.span)
        instances.append(replace(
            instance, iid=iid, span=span, substitutions=tuple(substitutions),
            context_id=context.id, parent_id=parent, module_id=target,
            instance_path=(instance.name,) if instance.name else (),
        ))
        if instance.span is not None:
            instances_by_span.setdefault(instance.span, []).append((instance.name, iid))
        symbols.append(Symbol(
            uid=f"instance:{ordinal}", sid=iid, kind=SymbolKind.MODULE_INSTANCE,
            name=instance.name, module=instance.module, span=span, context_id=context.id,
        ))
        add(parent, iid, EdgeKind.CONTAINS)
        add(iid, target, EdgeKind.INSTANTIATES_MODULE, span, span_kind="instance")

    # Only explicit EXTENDS chains allow a nested wrapper to be inherited.
    imports = {m.name: {m.name} for m in result.modules if m.name == m.module_file}
    for m in result.modules:
        if headers.get(m.uid) and m.name in imports:
            imports[m.name].update(name for name, _ in headers[m.uid][1])
    if result.instance_wrappers:
        for names in imports.values():
            pending = list(names)
            while pending:
                for name in imports.get(pending.pop(), set()) - names:
                    names.add(name)
                    pending.append(name)
    raw_instances = [replace(inst, span=raw.span) for inst, raw in zip(instances, result.instances, strict=True)]
    module_comments = {}
    instance_gaps = sum(i.parent_id is None or i.module_id is None for i in instances)
    for symbol in result.symbols:
        mapped_span = mapped(symbol.span)
        statement = sources[symbol.span.path].excerpt(symbol.span) if mapped_span and symbol.span else None
        comments = None
        if statement:
            comments = _source_comments(statement)
        if symbol.kind == SymbolKind.MODULE:
            if symbol.span and symbol.span.path in sources:
                path = symbol.span.path
                if path not in module_comments:
                    module_comments[path] = _source_comments(sources[path].text)
                comments = module_comments[path]
            header = headers.get(symbol.uid)
            mapped_span = header[0] if header else mapped_span
            statement = symbol.name
        kind = symbol.kind
        if kind == SymbolKind.BOUND:
            kind = {2: SymbolKind.CONSTANT, 3: SymbolKind.VARIABLE}.get(symbol.kind_code, kind)
        instance_id = None
        if symbol.span is not None and kind in {SymbolKind.OPERATOR, SymbolKind.THEOREM, SymbolKind.ASSUMPTION}:
            matches = [iid for name, iid in instances_by_span.get(symbol.span, ())
                       if not name or (symbol.name.startswith(name + "!") and symbol.name.count("!") == 1)]
            if len(matches) == 1:
                instance_id = matches[0]
        origin_id = None
        origin = by_sid.get(symbol.origin_id)
        if (origin and origin.span and origin.span.path in sources and origin.kind == symbol.kind
                and (symbol.name == origin.name or symbol.name.endswith("!" + origin.name))):
            origin_id = ids[origin.uid]
        path = ()
        if origin_id and symbol.uid in result.instance_wrappers:
            path = _instance_path(symbol, result.instance_wrappers[symbol.uid], origin, raw_instances, imports)
            if path:
                instance_id = path[0]
        if instance_id and not origin_id:
            instance_gaps += 1
            graph_gaps.add(CoverageGap("unverified_instance", ids[symbol.uid]))
        if kind in {SymbolKind.OPERATOR, SymbolKind.THEOREM, SymbolKind.ASSUMPTION} and "!" in symbol.name and not instance_id:
            instance_gaps += 1
            graph_gaps.add(CoverageGap("unverified_instance", ids[symbol.uid]))
            diagnostics.append(Diagnostic(
                DiagnosticCode.COVERAGE_LIMITATION, Severity.WARNING,
                f"SANY does not identify the full instance context for {symbol.name}", mapped_span,
            ))
        visibility = None
        if kind in {SymbolKind.OPERATOR, SymbolKind.THEOREM, SymbolKind.ASSUMPTION}:
            if statement and next(_tokens(statement), ("", 0, 0))[0] == "LOCAL":
                visibility = "local"
            elif symbol.uid not in exports:
                visibility = "lexical"
            else:
                visibility = "module"
        sid = ids[symbol.uid]
        symbols.append(replace(
            symbol, sid=sid, kind=kind, span=mapped_span, context_id=context.id,
            instance_id=instance_id, origin_id=origin_id, instance_path=path, visibility=visibility, statement=statement,
            comments=comments or None,
        ))
        if instance_id:
            instance_members.add(symbol.uid)
            add(instance_id, sid, EdgeKind.CONTAINS)
        if kind in {SymbolKind.OPERATOR, SymbolKind.THEOREM, SymbolKind.PROOF_STEP, SymbolKind.ASSUMPTION,
                    SymbolKind.MODULE} and symbol.uid not in scanned:
            reason = "skipped_instance_body" if origin_id or instance_id else "unscanned_body"
            graph_gaps.add(CoverageGap(reason, sid))

    for ref in result.references:
        owner = by_sid.get(ref.source_sid)
        source = ids.get(owner.uid) if owner else ids.get(aliases.get(ref.source_uid))
        target = ids.get(ref.target_uid) or ids.get(aliases.get(ref.target_uid))
        if ref.kind in {RefKind.THEOREM_DEFINITION, RefKind.ASSUMPTION_USE, RefKind.PROOF_ONLY}:
            continue
        if ref.kind == RefKind.MODULE_EXPORT:
            continue
        if ref.role == "metadata" or ref.kind in {RefKind.INSTANCE_FORMAL, RefKind.INSTANCE_VALUE}:
            continue
        if ref.role == "declaration" or ref.kind == RefKind.PROOF_STEP_ORDER:
            add(source, target, EdgeKind.CONTAINS)
            continue
        if source is None or target is None:
            graph_gaps.add(CoverageGap("unresolved_reference", source, target))
            diagnostics.append(Diagnostic(
                DiagnosticCode.UNRESOLVED_REFERENCE, Severity.WARNING,
                f"Unrepresented reference {ref.source_uid} -> {ref.target_uid}",
            ))
            continue
        kind = {
            RefKind.PROOF_FACT: EdgeKind.CITES,
            RefKind.PROOF_DEF: EdgeKind.EXPANDS,
        }.get(ref.kind, EdgeKind.REFERENCES)
        if ref.target_name == "LAMBDA" and ref.kind == RefKind.PROOF_FACT:
            graph_gaps.add(CoverageGap("unresolved_selector", source, kind=kind))
        span = mapped(ref.span)
        application = None
        span_kind = "application" if span else None
        if kind == EdgeKind.EXPANDS:
            span = def_spans.get((aliases.get(ref.source_uid, ref.source_uid), ref.occurrence))
            span_kind = "token" if span else None
        elif span and ref.span:
            source_file = sources[ref.span.path]
            exact = _prefix_span(source_file, ref.span, ref.target_name)
            if not exact and ref.token_span:
                exact = _operator_token(source_file, ref)
                if exact and exact != span:
                    application = span
            if exact:
                span, span_kind = exact, "token"
        add(source, target, kind, span, ref.kind, span_kind, application, ref.occurrence)

    for module in result.modules:
        owner = by_uid.get(module.uid)
        for uid in module.export_uids:
            imported = by_uid.get(aliases.get(uid, uid))
            if (
                imported and owner and imported.module == owner.module and imported.uid != owner.uid
                and imported.uid not in instance_members and imported.module not in nested_files
            ):
                add(ids[owner.uid], ids[imported.uid], EdgeKind.CONTAINS)
        header = headers.get(module.uid)
        if header is None:
            graph_gaps.add(CoverageGap("unverified_declaration", ids.get(module.uid)))
            diagnostics.append(Diagnostic(
                DiagnosticCode.SOURCE_MAPPING_UNAVAILABLE, Severity.WARNING,
                f"No verified source header for module {module.name}",
            ))
            continue
        for name, span in header[1]:
            target = resolve_module(name)
            if target is None:
                diagnostics.append(Diagnostic(
                    DiagnosticCode.UNRESOLVED_REFERENCE, Severity.WARNING, f"Unmapped EXTENDS target {name}", span,
                ))
            else:
                add(ids[module.uid], target, EdgeKind.EXTENDS_MODULE, span, span_kind="token")

    def fact(fact_ref: FactRef) -> FactRef:
        span = mapped(fact_ref.span)
        if span and fact_ref.span:
            span = _prefix_span(sources[fact_ref.span.path], fact_ref.span, fact_ref.name) or span
        return replace(fact_ref, target_id=ids.get(aliases.get(fact_ref.uid, fact_ref.uid)), span=span)

    def definition(owner_uid: str | None, def_ref: DefRef) -> DefRef:
        return replace(
            def_ref, target_id=ids.get(aliases.get(def_ref.uid, def_ref.uid)),
            span=def_spans.get((owner_uid, def_ref.occurrence)), clause_span=mapped(def_ref.clause_span),
        )

    proofs = []
    for proof in result.proofs:
        uid = aliases.get(proof.theorem_uid, proof.theorem_uid)
        if uid not in ids:
            continue
        steps = tuple(replace(
            step, symbol_id=ids.get(step.def_uid or step.node_uid), span=mapped(step.span),
            facts=tuple(fact(ref) for ref in step.facts),
            defs=tuple(definition(step.def_uid or step.node_uid, ref) for ref in step.defs),
        ) for step in proof.steps)
        proofs.append(replace(
            proof, theorem_sid=ids[uid], steps=steps,
            root_by_facts=tuple(fact(ref) for ref in proof.root_by_facts),
            root_by_defs=tuple(definition(uid, ref) for ref in proof.root_by_defs),
            directives=tuple(definition(uid, ref) for ref in proof.directives),
        ))

    token_count = application_count = missing_count = 0
    missing_defs = False
    for edge in edges:
        if edge.kind not in {EdgeKind.REFERENCES, EdgeKind.CITES, EdgeKind.EXPANDS} or edge.detail == "substitution_value":
            continue
        if edge.span_kind == "token":
            token_count += 1
        elif edge.span_kind == "application":
            application_count += 1
        else:
            missing_count += 1
            missing_defs |= edge.kind == EdgeKind.EXPANDS
    if not missing_defs:
        diagnostics = [d for d in diagnostics if d.code != DiagnosticCode.PROOF_DEF_LOCATION_UNAVAILABLE]
    incomplete_spans = bool(application_count or missing_count)
    if incomplete_spans:
        diagnostics.append(Diagnostic(
            DiagnosticCode.COVERAGE_LIMITATION, Severity.INFO,
            "Some SANY references have application spans or missing locations; exact token positions are unavailable.",
        ))
    if instances:
        diagnostics.append(Diagnostic(
            DiagnosticCode.COVERAGE_LIMITATION, Severity.INFO,
            "Instance expansion declarations use the INSTANCE source span. "
            "Origin links and full instance paths are available only for verified bindings.",
        ))
    if any(d.severity in {Severity.WARNING, Severity.ERROR} and d.code not in {
        DiagnosticCode.BODY_REFERENCES_DROPPED, DiagnosticCode.COVERAGE_LIMITATION,
    } for d in diagnostics):
        graph_gaps.add(CoverageGap("unlocalized_diagnostic"))
    partial = incomplete_spans or bool(instances) or any(
        d.severity in {Severity.WARNING, Severity.ERROR} or d.code == DiagnosticCode.MISSING_LOCATION
        for d in diagnostics
    )
    binding_gaps = any(d.severity in {Severity.WARNING, Severity.ERROR} for d in diagnostics)
    # A synthesized selector without a verified step target is not a direct citation.
    binding_gaps |= any(ref.kind == RefKind.PROOF_FACT and ref.target_name == "LAMBDA"
                        for ref in result.references)
    locations = incomplete_spans or any(d.code == DiagnosticCode.MISSING_LOCATION for d in diagnostics)
    details = CoverageDetails(
        bindings=Completeness.PARTIAL if binding_gaps or instances else Completeness.COMPLETE,
        locations=Completeness.PARTIAL if locations else Completeness.COMPLETE,
        instances=Completeness.PARTIAL if instance_gaps else Completeness.COMPLETE,
        token_edges=token_count, application_edges=application_count, missing_edges=missing_count,
        instance_count=len(instances), instance_gaps=instance_gaps,
    )
    diagnostics = [
        replace(diagnostic, span=mapped(diagnostic.span))
        if diagnostic.span and diagnostic.span.path in sources else diagnostic
        for diagnostic in diagnostics
    ]
    return AnalysisBatch(
        context_id=context.id,
        snapshot_id=snapshot.id,
        symbols=tuple(symbols),
        edges=tuple(sorted(edges, key=edge_sort_key)),
        diagnostics=tuple(diagnostics),
        input_digests=tuple(sorted(
            (source.path, source.digest) for source in sources.values() if source.digest is not None
        )),
        completeness=Completeness.PARTIAL if partial else Completeness.COMPLETE,
        coverage_details=details, analysis_version=SanyAdapter.analysis_version,
        graph_gaps=tuple(sorted(graph_gaps, key=lambda gap: (gap.reason, gap.owner_id or "",
                         gap.target_id or "", gap.kind or ""))) if result.scanned_owners is not None else None,
        instances=tuple(instances),
        proofs=tuple(proofs),
    )
