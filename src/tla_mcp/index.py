"""Application orchestration for publishing and incrementally refreshing semantic graphs."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from multiprocessing import get_context
from typing import Protocol, runtime_checkable

from tla_mcp.config import validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    ResolutionContext,
    Snapshot,
    SymbolKind,
    WorkspaceConfig,
    combined_coverage,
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


@dataclass(frozen=True, slots=True)
class CacheEntry:
    completeness: Completeness
    input_digests: tuple[tuple[str, str], ...]
    analysis_version: int = 0


class IndexStore(Protocol):
    def open_snapshot(self, workspace_id: str, snapshot_id: str | None = None) -> Snapshot: ...

    def read_cache(self, workspace_id: str) -> tuple[Snapshot, dict[str, CacheEntry]]: ...

    def read_batch(self, snapshot_id: str, context_id: str) -> AnalysisBatch: ...

    def advance_head(self, snapshot: Snapshot) -> None: ...

    def open_publication(self, snapshot: Snapshot, contexts: tuple[ResolutionContext, ...]) -> SnapshotPublication:
        """Stream validated batches to disk before a single atomic publication."""
        ...

    def replace_snapshot(
        self, snapshot: Snapshot, batches: tuple[AnalysisBatch, ...], *,
        contexts: tuple[ResolutionContext, ...] = (), validate: Callable[[], None] | None = None,
    ) -> None:
        """Revalidate captured inputs and atomically publish the complete generation."""
        ...


class SnapshotPublication(Protocol):
    """Staging boundary used to stream completed batches to disk before one atomic publish."""

    def stage(self, context: ResolutionContext, batch: AnalysisBatch) -> None:
        """Validate and persist one completed batch without making it visible."""
        ...

    def publish(self, *, validate: Callable[[], None] | None = None) -> None:
        """Publish atomically or leave the previous generation intact.

        For each context of the same snapshot, prefer complete over partial over
        unavailable, then the higher analysis version. Keep the incumbent on ties.
        Validate the captured inputs before advancing the head in that transaction.
        """
        ...

    def close(self) -> None: ...


def coverage(batches: tuple[AnalysisBatch, ...]) -> Completeness:
    return combined_coverage(batch.completeness for batch in batches)


def publication_rank(completeness: Completeness, version: int) -> tuple[int, int]:
    precedence = {Completeness.UNAVAILABLE: 0, Completeness.PARTIAL: 1, Completeness.COMPLETE: 2}
    return precedence[completeness], version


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
    config: WorkspaceConfig, context: ResolutionContext, old: Snapshot, new: Snapshot, batch: CacheEntry,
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

    symbols = tuple(replace(s, sid=ids[s.id], instance_id=optional(s.instance_id),
                            instance_path=tuple(ids[site] for site in s.instance_path),
                            origin_id=optional(s.origin_id)) for s in batch.symbols)
    edges = tuple(sorted(
        (replace(e, source_id=ids[e.source_id], target_id=ids[e.target_id]) for e in batch.edges),
        key=lambda e: (e.source_id, e.target_id, e.kind, str(e.span), e.detail or "", e.span_kind or "",
                       e.occurrence or 0, str(e.application_span)),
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
        directives=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in proof.directives),
        steps=tuple(replace(
            step, symbol_id=optional(step.symbol_id),
            facts=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in step.facts),
            defs=tuple(replace(ref, target_id=optional(ref.target_id)) for ref in step.defs),
        ) for step in proof.steps),
    ) for proof in batch.proofs)
    gaps = None if batch.graph_gaps is None else tuple(
        replace(gap, owner_id=optional(gap.owner_id), target_id=optional(gap.target_id))
        for gap in batch.graph_gaps
    )
    return replace(batch, snapshot_id=snapshot.id, symbols=symbols, edges=edges, instances=instances, proofs=proofs,
                   graph_gaps=gaps)


def _analyse_and_stage(analyse: Callable, stage: Callable, context: ResolutionContext,
                       retry_oom: bool = False) -> bool:
    batch = analyse(context)
    if retry_oom and any(d.code == "oom" for d in batch.diagnostics):
        return False
    stage(context, batch)
    return True


class SemanticIndex:
    """Coordinate discovery, semantic analysis and atomic index publication."""

    def __init__(self, analyzer: SemanticAnalyzer, store: IndexStore, *, processes: bool = False,
                 oom_retry: SemanticAnalyzer | None = None):
        self.analyzer = analyzer
        self.store = store
        self.processes = processes
        self.oom_retry = oom_retry

    def refresh(self, workspace: WorkspaceConfig, *, progress: ProgressCallback | None = None) -> Snapshot:
        config = validate_config(workspace)
        if progress is not None:
            progress("Discovering and capturing inputs", 0, 0)
        contexts, snapshot = capture_workspace(config)
        if progress is not None:
            progress("Loading previous index", 0, 0)
        try:
            previous, previous_batches = self.store.read_cache(snapshot.workspace_id)
        except KeyError:
            previous, previous_batches = None, {}
        total = len(contexts)

        # A single pass in discovery order both reports reuse and partitions the work.
        # Reused batches are restated from the previous generation rather than re-analysed.
        reused: list[ResolutionContext] = []
        pending: list[ResolutionContext] = []
        version = getattr(self.analyzer, "analysis_version", None)
        for context in contexts:
            cached = previous_batches.get(context.id)
            if (previous and cached and (version is None or cached.analysis_version == version)
                    and _can_reuse(config, context, previous, snapshot, cached)):
                if progress is not None:
                    progress(f"Reusing {context.root_module}", len(reused), total)
                reused.append(context)
            else:
                pending.append(context)

        if not pending and previous and previous.id == snapshot.id:
            # Nothing changed: revalidate and advance the head without republishing data.
            if progress is not None:
                progress("Publishing index", total, total)
            self.store.advance_head(snapshot)
            return self.store.open_snapshot(snapshot.workspace_id, snapshot.id)

        # Stream each completed batch into the sidecar so peak memory tracks the number of
        # in-flight analyses instead of the size of the whole generation.
        publication = self.store.open_publication(snapshot, contexts)
        try:
            if previous is not None:
                for context in reused:
                    batch = self.store.read_batch(previous.id, context.id)
                    publication.stage(context, _rebase(batch, snapshot))
                    del batch

            def default_analyse(context: ResolutionContext) -> AnalysisBatch:
                return self.analyzer.analyse(context, snapshot)

            base_analyse = (
                self.analyzer.prepare(config, contexts, snapshot)
                if isinstance(self.analyzer, PreparedSemanticAnalyzer) else default_analyse
            )

            retry = []
            completed = len(reused)
            workers = min(len(pending), config.execution_limits.max_workers)
            if workers <= 1:
                for context in pending:
                    if progress is not None:
                        progress(f"Analysing {context.root_module}", completed, total)
                    if _analyse_and_stage(base_analyse, publication.stage, context, self.oom_retry is not None):
                        completed += 1
                    else:
                        retry.append(context)
            else:
                # A spawned worker can parse XML without contending for the parent's GIL.
                # Only completion signals cross the process boundary.
                if self.processes:
                    executor = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn"))
                else:
                    executor = ThreadPoolExecutor(max_workers=workers)
                try:
                    if progress is not None:
                        progress(f"Analysing with {workers} workers", completed, total)
                    futures = {executor.submit(_analyse_and_stage, base_analyse, publication.stage, context,
                                               self.oom_retry is not None): context for context in pending}
                    for future in as_completed(futures):
                        context = futures[future]
                        if not future.result():
                            retry.append(context)
                            continue
                        completed += 1
                        if progress is not None:
                            progress(f"Analysed {context.root_module}", completed, total)
                finally:
                    executor.shutdown(wait=True, cancel_futures=True)

            if retry and self.oom_retry is not None:
                # Finish the regular pool before using the larger heap. Only one retry
                # may run at a time, and its failure is staged like any other result.
                for context in sorted(retry, key=lambda item: item.root_module):
                    if progress is not None:
                        progress(f"Retrying OOM {context.root_module}", completed, total)
                    publication.stage(context, self.oom_retry.analyse(context, snapshot))
                    completed += 1
                    if progress is not None:
                        progress(f"Analysed {context.root_module}", completed, total)
            if progress is not None:
                progress("Publishing index", total, total)
            publication.publish()
        finally:
            publication.close()
        return self.store.open_snapshot(snapshot.workspace_id, snapshot.id)
