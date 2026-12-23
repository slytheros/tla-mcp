"""Streaming reader for SANY ``XMLExporter`` output (tla2tools 1.7.4).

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

import re
import time
import xml.parsers.expat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from tla_mcp.domain import (
    AnalysisResult,
    DefRef,
    Diagnostic,
    DiagnosticCode,
    ExtendsEdge,
    FactRef,
    InstanceSubstitution,
    ModuleInfo,
    ModuleInstance,
    ProofOutline,
    ProofStep,
    Reference,
    RefKind,
    Severity,
    SourceSpan,
    Symbol,
    SymbolKind,
)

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
    """Mutable per-entry record assembled by the expat handlers."""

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


def _make_span(loc: dict[str, Any]) -> SourceSpan:
    return SourceSpan(
        path=str(loc.get("filename", "")),
        start_line=int(loc.get("lb", 0)),
        start_column=int(loc.get("cb", 0)),
        end_line=int(loc.get("le", 0)),
        end_column=int(loc.get("ce", 0)) + 1,
    )


class _Walker:
    """Expat state machine turning the flat export into entry records."""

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
        #: target uid -> occurrence count; bounded by distinct uids, so it
        #: keeps dangling detection possible for streamed/dropped refs.
        self._body_hist: dict[str, int] = {}
        self._parser = xml.parsers.expat.ParserCreate()
        self._parser.StartElementHandler = self._start
        self._parser.EndElementHandler = self._end
        self._parser.CharacterDataHandler = self._chars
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

    # -- expat handlers -------------------------------------------------
    def _start(self, name: str, attrs: dict[str, str]) -> None:
        depth = len(self._stack)
        self._stack.append(name)
        self._spans.append(None)
        self._texts.append([] if name in TEXT_TAGS else None)
        if name == "entry":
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
            subst: dict[str, Any] = {"formal": None, "value_refs": [], "value_literals": []}
            self._inst_stack[-1]["substs"].append(subst)
            self._inst_stack[-1]["cur"] = subst
        if self._entry is not None and self._entry.kind is None and name not in ("entry", "UID"):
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
        if rk in _BODY_REFKINDS:
            self._record_body_ref(entry, tag, uid, rk, depth)
            return
        rec = {
            "tag": tag,
            "uid": uid,
            "span": self._nearest_span(depth),
            "refkind": rk,
        }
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
            entry.defs.append(rec)
        elif rk == RefKind.PROOF_ONLY:
            entry.only_uids.append(uid)

    def _record_body_ref(self, entry: _EntryRec, tag: str, uid: str, rk: RefKind, depth: int) -> None:
        """Tier-2 reference: histogram it, then stream, keep inline, or drop."""
        self._body_total += 1
        self._body_hist[uid] = self._body_hist.get(uid, 0) + 1
        if self._body_ref_sink is not None:
            self._body_ref_sink(BodyRef(entry.uid or "", tag, uid, rk, self._nearest_span(depth)))
        elif len(self._body_kept) < self._body_cap:
            self._body_kept.append(
                (entry, {"tag": tag, "uid": uid, "span": self._nearest_span(depth), "refkind": rk})
            )
        else:
            self._body_dropped += 1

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

    def _build(self, *, standard_names: frozenset[str], xml_bytes: int, parse_seconds: float) -> AnalysisResult:
        by_uid: dict[str, _EntryRec] = {}
        for entry in self.entries:
            if entry.uid is not None:
                by_uid[entry.uid] = entry

        # --- stable ids for symbol entries (collision -> "#<uid>" suffix) ---
        sym_entries = [e for e in self.entries if e.kind in SYMBOL_KINDS and e.uid is not None]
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
                kind=self._symbol_kind(entry),
                name=entry.uniquename or "",
                module=self._module_of(entry),
                arity=entry.arity or 0,
                level=entry.level or 0,
                span=span,
                kind_code=entry.kind_code,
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
            if not entry.step_uids and is_step_def:
                continue  # a plain proof step, not a root
            steps: list[ProofStep] = []
            for step_uid in entry.step_uids:
                step_node = node_by_uid.get(step_uid)
                if step_node is None:
                    continue
                step_def = def_by_uid.get(step_node.def_uid) if step_node.def_uid is not None else None
                step_name = (step_def.uniquename if step_def is not None and step_def.uniquename else "") or f"#{step_uid}"
                match = STEP_NAME_RE.match(step_name)
                is_qed = step_def is not None and any(builtin_name.get(q) == QED_BUILTIN for q in step_def.qed_uids)
                steps.append(
                    ProofStep(
                        node_uid=step_uid,
                        def_uid=step_node.def_uid or "",
                        name=step_name,
                        level=int(match.group(1)) if match else None,
                        is_qed=is_qed,
                        span=_make_span(step_node.span) if step_node.span else None,
                        facts=tuple(fact_ref(f) for f in step_node.facts),
                        defs=def_refs(step_node.defs),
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
                    root_by_defs=def_refs(entry.defs),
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
                message="SANY exports DEF targets and their enclosing BY clause, but omits individual DEF occurrence locations",
            ))
        for ref in dangling[:MAX_DIAGNOSTIC_SAMPLES]:
            diagnostics.append(
                Diagnostic(
                    code=DiagnosticCode.UNRESOLVED_REFERENCE,
                    severity=Severity.WARNING,
                    message=f"{ref['tag']} targets UID {ref['uid']}, which is absent from the export",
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
                        "uid(s) absent from the export (aggregate; not individually sampled)"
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
                    message=f"{self.missing_location} entry/entries carry no <location>; spans unavailable",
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
                        "its step is unreachable from any <steps> list"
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
        )


def walk_xml(
    xml_path: str | Path,
    *,
    standard_names: frozenset[str] = frozenset(),
    xml_bytes: int | None = None,
    body_ref_sink: Callable[[BodyRef], None] | None = None,
    max_body_references: int = DEFAULT_MAX_BODY_REFERENCES,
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
    walker = _Walker(body_ref_sink=body_ref_sink, max_body_references=max_body_references)
    started = time.monotonic()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(CHUNK_BYTES)
            if not chunk:
                break
            walker._parser.Parse(chunk, False)
        walker._parser.Parse(b"", True)
    parse_seconds = round(time.monotonic() - started, 3)
    return walker._build(standard_names=standard_names, xml_bytes=xml_bytes, parse_seconds=parse_seconds)