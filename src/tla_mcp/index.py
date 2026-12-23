"""Application orchestration for publishing and incrementally refreshing semantic graphs."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from typing import Protocol, runtime_checkable

from tla_mcp.config import validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    ResolutionContext,
    Snapshot,
    SymbolKind,
    WorkspaceConfig,
    semantic_identity,
)
from tla_mcp.workspace import capture_workspace

# Message, completed modules and total modules (zero during setup).
ProgressCallback = Callable[[str, int, int], None]


class SemanticAnalyzer(Protocol):
    """Analyze contexts independently, supporting concurrency when multiple workers are approved."""

    def analyse(self, context: ResolutionContext, snapshot: Snapshot) -> AnalysisBatch: ...


@runtime_checkable
class PreparedSemanticAnalyzer(Protocol):
    def prepare(
        self, workspace: WorkspaceConfig, contexts: tuple[ResolutionContext, ...], snapshot: Snapshot,
    ) -> Callable[[ResolutionContext], AnalysisBatch]:
        """Bind analysis to the index's captured inputs; callable must support concurrent use."""
        ...


class IndexStore(Protocol):
    def open_snapshot(self, workspace_id: str, snapshot_id: str | None = None) -> Snapshot: ...

    def read_generation(
        self, workspace_id: str, snapshot_id: str | None = None,
    ) -> tuple[Snapshot, tuple[AnalysisBatch, ...]]: ...

    def replace_snapshot(
        self, snapshot: Snapshot, batches: tuple[AnalysisBatch, ...], *,
        contexts: tuple[ResolutionContext, ...] = (), validate: Callable[[], None] | None = None,
    ) -> None:
        """Revalidate captured inputs and atomically publish the complete generation."""
        ...


def coverage(batches: tuple[AnalysisBatch, ...]) -> Completeness:
    if all(batch.completeness == Completeness.COMPLETE for batch in batches):
        return Completeness.COMPLETE
    if all(batch.completeness == Completeness.UNAVAILABLE for batch in batches):
        return Completeness.UNAVAILABLE
    return Completeness.PARTIAL


def _candidate_paths(config: WorkspaceConfig, context: ResolutionContext, snapshot: Snapshot) -> set[str]:
    """Inventory potential first-match modules, including additions that shadow bundled modules."""
    directories = set()
    for library in context.ordered_library_paths:
        if library.is_relative_to(config.root):
            directories.add(library.relative_to(config.root).as_posix())
        else:
            directories.add(f"library://{config.module_search_paths.index(library)}")
    return {
        path for path, _ in snapshot.source_digests
        if path.endswith(".tla") and (path.rpartition("/")[0] or ".") in directories
    }


def _can_reuse(
    config: WorkspaceConfig, context: ResolutionContext, old: Snapshot, new: Snapshot, batch: AnalysisBatch,
) -> bool:
    if batch.completeness == Completeness.UNAVAILABLE or old.toolchain_digest != new.toolchain_digest:
        return False
    manifest = dict(new.source_digests)
    if not batch.input_digests or any(manifest.get(path) != digest for path, digest in batch.input_digests):
        return False
    return _candidate_paths(config, context, old) == _candidate_paths(config, context, new)


def _rebase(batch: AnalysisBatch, snapshot: Snapshot) -> AnalysisBatch:
    """Retain binding information but assign IDs in the new snapshot's namespace."""
    if batch.snapshot_id == snapshot.id:
        return batch
    ids = {}
    for symbol in batch.symbols:
        if symbol.kind == SymbolKind.MODULE_INSTANCE:
            kind, value = "instance", symbol.uid.removeprefix("instance:")
        else:
            kind, value = "symbol", symbol.uid
        ids[symbol.id] = semantic_identity(snapshot.id, batch.context_id, kind, value)

    def optional(identity: str | None) -> str | None:
        return ids[identity] if identity is not None else None

    symbols = tuple(replace(s, sid=ids[s.id], instance_id=optional(s.instance_id)) for s in batch.symbols)
    edges = tuple(sorted(
        (replace(e, source_id=ids[e.source_id], target_id=ids[e.target_id]) for e in batch.edges),
        key=lambda e: (e.source_id, e.target_id, e.kind, str(e.span), e.detail or "", e.span_kind or ""),
    ))
    instances = tuple(replace(
        instance,
        iid=ids[instance.iid], parent_id=optional(instance.parent_id), module_id=optional(instance.module_id),
        substitutions=tuple(replace(
            substitution, formal_sid=optional(substitution.formal_sid),
            value_refs=tuple(replace(
                ref, source_sid=ids[ref.source_sid], target_sid=optional(ref.target_sid)
            ) for ref in substitution.value_refs),
        ) for substitution in instance.substitutions),
    ) for instance in batch.instances)
    proofs = tuple(replace(
        proof, theorem_sid=ids[proof.theorem_sid],
        root_by_facts=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in proof.root_by_facts),
        root_by_defs=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in proof.root_by_defs),
        steps=tuple(replace(
            step, symbol_id=optional(step.symbol_id),
            facts=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in step.facts),
            defs=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in step.defs),
        ) for step in proof.steps),
    ) for proof in batch.proofs)
    return replace(batch, snapshot_id=snapshot.id, symbols=symbols, edges=edges, instances=instances, proofs=proofs)


class SemanticIndex:
    """Coordinate discovery, semantic analysis and atomic index publication."""

    def __init__(self, analyzer: SemanticAnalyzer, store: IndexStore):
        self.analyzer = analyzer
        self.store = store

    def refresh(self, workspace: WorkspaceConfig, *, progress: ProgressCallback | None = None) -> Snapshot:
        config = validate_config(workspace)
        if progress is not None:
            progress("Discovering and capturing inputs", 0, 0)
        contexts, snapshot = capture_workspace(config)
        if progress is not None:
            progress("Loading previous index", 0, 0)
        try:
            previous, stored_batches = self.store.read_generation(snapshot.workspace_id)
        except KeyError:
            previous, stored_batches = None, ()
        previous_batches = {batch.context_id: batch for batch in stored_batches}
        batches: dict[str, AnalysisBatch] = {}
        total = len(contexts)

        def record(context: ResolutionContext, batch: AnalysisBatch) -> None:
            if batch.context_id != context.id or batch.snapshot_id != snapshot.id:
                raise ValueError("Analyzer returned a batch for a different context or snapshot")
            if any(diagnostic.code == "snapshot_mismatch" for diagnostic in batch.diagnostics):
                raise ValueError("Source snapshot changed during analysis")
            batches[context.id] = batch

        pending = []
        for context in contexts:
            cached = previous_batches.get(context.id)
            if previous and cached and _can_reuse(config, context, previous, snapshot, cached):
                if progress is not None:
                    progress(f"Reusing {context.root_module}", len(batches), total)
                record(context, _rebase(cached, snapshot))
            else:
                pending.append(context)

        def analyse(context: ResolutionContext) -> AnalysisBatch:
            return self.analyzer.analyse(context, snapshot)

        if pending and isinstance(self.analyzer, PreparedSemanticAnalyzer):
            analyse = self.analyzer.prepare(config, contexts, snapshot)
        workers = min(len(pending), config.execution_limits.max_workers)
        if workers <= 1:
            for context in pending:
                if progress is not None:
                    progress(f"Analysing {context.root_module}", len(batches), total)
                record(context, analyse(context))
        else:
            executor = ThreadPoolExecutor(max_workers=workers)
            try:
                if progress is not None:
                    progress(f"Analysing with {workers} workers", len(batches), total)
                futures = {executor.submit(analyse, context): context for context in pending}
                for future in as_completed(futures):
                    context = futures[future]
                    record(context, future.result())
                    if progress is not None:
                        progress(f"Analysed {context.root_module}", len(batches), total)
            finally:
                executor.shutdown(wait=True, cancel_futures=True)

        result = tuple(batches[context.id] for context in contexts)
        if progress is not None:
            progress("Publishing index", total, total)
        self.store.replace_snapshot(snapshot, result, contexts=contexts)
        return self.store.open_snapshot(snapshot.workspace_id, snapshot.id)
