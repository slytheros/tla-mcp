"""Application orchestration for publishing and incrementally refreshing semantic graphs."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, replace
from multiprocessing import get_context
from pathlib import Path
from typing import Protocol, runtime_checkable

from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    Diagnostic,
    ResolutionContext,
    Severity,
    Snapshot,
    SymbolKind,
    WorkspaceConfig,
    combined_coverage,
    edge_sort_key,
    semantic_identity,
)
from tla_mcp.workspace import capture_workspace, import_names

# Message, completed modules and total modules (zero during setup).
ProgressCallback = Callable[[str, int, int], None]
# Pending placeholders must lose to every real analysis, including legacy version zero.
PENDING_VERSION = -1


class SourceChanged(ValueError):
    """The captured sources changed before the staged graph could be published."""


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
    root_module: str = ""
    bundled_modules: tuple[str, ...] | None = None


class IndexStore(Protocol):
    def open_snapshot(self, workspace_id: str, snapshot_id: str | None = None) -> Snapshot: ...

    def read_cache(self, workspace_id: str, snapshot_id: str | None = None) -> tuple[Snapshot, dict[str, CacheEntry]]: ...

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


class InputChanges:
    """Compare the captures once and apply the same checks to every context."""

    def __init__(self, config: WorkspaceConfig, previous: Snapshot, current: Snapshot):
        self.config = config
        self.toolchain_changed = previous.toolchain_digest != current.toolchain_digest
        self.manifest = dict(current.source_digests)
        old_paths = {path for path, _ in previous.source_digests}
        self.candidates: dict[str, set[str]] = {}
        for path in old_paths ^ self.manifest.keys():
            if path.endswith(".tla"):
                directory = path.rpartition("/")[0] or "."
                self.candidates.setdefault(directory, set()).add(path)

    def affected(self, context: ResolutionContext, batch: CacheEntry) -> set[str]:
        if self.toolchain_changed or not batch.input_digests:
            return {context.root_module}
        changed = {path for path, digest in batch.input_digests if self.manifest.get(path) != digest}
        # A complete inventory lets us ignore unrelated candidates. Older or
        # incomplete batches cannot rule out a missing or bundled dependency.
        resolved = None
        if batch.bundled_modules is not None:
            resolved = {Path(path).stem: path for path, _ in batch.input_digests}
            resolved.update({name: None for name in batch.bundled_modules})
        for library in context.ordered_library_paths:
            if library.is_relative_to(self.config.root):
                directory = library.relative_to(self.config.root).as_posix()
            else:
                directory = f"library://{self.config.module_search_paths.index(library)}"
            candidates = self.candidates.get(directory, ())
            if resolved is None:
                changed.update(candidates)
                continue
            for path in candidates:
                name = Path(path).stem
                if name in resolved and path in self.manifest:
                    changed.add(path)
            # A later search directory cannot shadow a module already resolved here.
            for name, path in list(resolved.items()):
                if path and (path.rpartition("/")[0] or ".") == directory:
                    del resolved[name]
        return changed


def _targets(
    config: WorkspaceConfig, module: str, pending: list[ResolutionContext], cache: dict[str, CacheEntry],
    snapshot: Snapshot,
) -> set[str]:
    """Include known dependents and conservatively detect newly introduced imports.

    The old closure cannot contain a new EXTENDS or INSTANCE. A reference to a
    changed module name can overselect work, but only SANY establishes bindings.
    """
    roots = {context.root_module for context in pending}
    manifest = dict(snapshot.source_digests)
    inputs = {}
    changed = {}
    names = {}
    for context in pending:
        path = context.root_module
        entry = cache.get(context.id)
        closure = entry.input_digests if entry else ()
        inputs[path] = {name for name, _ in closure}
        changed[path] = {name for name, digest in closure if manifest.get(name) != digest}
        source = contained_path(config.root / path, config.root)
        names[path] = import_names(source.read_text(encoding="utf-8", errors="replace"))
    selected = {module}
    while True:
        # Follow changed dependencies in either direction, including new callers.
        selected_names = {Path(path).stem for path in selected}
        imports = set().union(*(inputs[path] for path in selected & roots))
        imported_names = set().union(*(names[path] for path in selected & roots))
        changed_imports = set().union(*(changed[path] for path in selected & roots))
        related = {path for path in roots if path in imports or Path(path).stem in imported_names
                   or inputs[path] & selected or names[path] & selected_names or changed[path] & changed_imports}
        if related <= selected:
            return selected
        selected.update(related)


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
        key=edge_sort_key,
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


class AnalysisPool:
    """Share the worker budget across refreshes without sharing a staging database.

    The coordinator owns all publication writes. An interrupted refresh can close
    its sidecar immediately, and a later request can adopt work for the same capture.
    """

    def __init__(self, workers: int):
        self.workers = workers
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tla-analysis")
        self.snapshot_id: str | None = None
        self.inflight: dict[ResolutionContext, Future[AnalysisBatch]] = {}

    def analyse(self, snapshot: Snapshot, contexts: list[ResolutionContext], analyse: Callable,
                interrupt: Future[None] | None) -> Iterator[tuple[ResolutionContext, AnalysisBatch]]:
        if self.snapshot_id != snapshot.id:
            for task in self.inflight.values():
                task.cancel()
            self.inflight.clear()
            self.snapshot_id = snapshot.id
        remaining = iter(contexts)
        active = {}
        while True:
            if interrupt is not None and interrupt.done():
                interrupt.result()
            while len(active) < self.workers and (context := next(remaining, None)) is not None:
                task = self.inflight.get(context)
                if task is None:
                    task = self.executor.submit(analyse, context)
                    self.inflight[context] = task
                active[task] = context
            if not active:
                break
            waiting = set(active)
            if interrupt is not None:
                waiting.add(interrupt)
            done, _ = wait(waiting, return_when=FIRST_COMPLETED)
            if interrupt in done:
                interrupt.result()
            for task in done:
                context = active.pop(task)
                del self.inflight[context]
                yield context, task.result()

    def close(self) -> None:
        self.executor.shutdown(wait=True, cancel_futures=True)


class SemanticIndex:
    """Coordinate discovery, semantic analysis and atomic index publication."""

    def __init__(self, analyzer: SemanticAnalyzer, store: IndexStore, *, processes: bool = False,
                 oom_retry: SemanticAnalyzer | None = None):
        self.analyzer = analyzer
        self.store = store
        self.processes = processes
        self.oom_retry = oom_retry

    def refresh(self, workspace: WorkspaceConfig, *, progress: ProgressCallback | None = None,
                module: str | None = None, preserve_on_failure: bool = False,
                pool: AnalysisPool | None = None, interrupt: Future[None] | None = None) -> Snapshot:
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
        changes = InputChanges(config, previous, snapshot) if previous else None
        for context in contexts:
            cached = previous_batches.get(context.id)
            if (changes and cached and cached.completeness != Completeness.UNAVAILABLE
                    and (version is None or cached.analysis_version == version)
                    and not changes.affected(context, cached)):
                if progress is not None:
                    progress(f"Reusing {context.root_module}", len(reused), total)
                reused.append(context)
            else:
                pending.append(context)

        deferred = []
        if module is not None:
            if module not in {context.root_module for context in contexts}:
                raise ValueError(f"Unknown workspace module: {module}")
            selected = _targets(config, module, pending, previous_batches, snapshot)
            deferred = [context for context in pending if context.root_module not in selected]
            pending = [context for context in pending if context.root_module in selected]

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

            for context in deferred:
                publication.stage(context, AnalysisBatch(
                    context.id, snapshot.id, analysis_version=PENDING_VERSION,
                    diagnostics=(Diagnostic("refresh_pending", Severity.INFO,
                                            f"Analysis pending for {context.root_module}"),),
                ))

            def stage_checked(context: ResolutionContext, batch: AnalysisBatch) -> None:
                if any(d.code == "snapshot_mismatch" for d in batch.diagnostics):
                    raise SourceChanged("Source snapshot changed during analysis")
                if batch.completeness == Completeness.UNAVAILABLE:
                    detail = batch.diagnostics[0].message if batch.diagnostics else "Analysis unavailable"
                    raise ValueError(f"{context.root_module}: {detail}")
                publication.stage(context, batch)

            stage = stage_checked if preserve_on_failure else publication.stage

            def default_analyse(context: ResolutionContext) -> AnalysisBatch:
                return self.analyzer.analyse(context, snapshot)

            base_analyse = (
                self.analyzer.prepare(config, contexts, snapshot)
                if isinstance(self.analyzer, PreparedSemanticAnalyzer) else default_analyse
            )

            retry = []
            completed = len(reused)
            workers = min(len(pending), config.execution_limits.max_workers)
            if pool is not None:
                for context, batch in pool.analyse(snapshot, pending, base_analyse, interrupt):
                    if self.oom_retry and any(d.code == "oom" for d in batch.diagnostics):
                        retry.append(context)
                        continue
                    stage(context, batch)
                    del batch
                    completed += 1
                    if progress is not None:
                        progress(f"Analysed {context.root_module}", completed, total)
            elif workers <= 1:
                for context in pending:
                    if progress is not None:
                        progress(f"Analysing {context.root_module}", completed, total)
                    if _analyse_and_stage(base_analyse, stage, context, self.oom_retry is not None):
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
                    futures = {executor.submit(_analyse_and_stage, base_analyse, stage, context,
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
                    stage(context, self.oom_retry.analyse(context, snapshot))
                    completed += 1
                    if progress is not None:
                        progress(f"Analysed {context.root_module}", completed, total)
            if progress is not None:
                progress("Publishing index", total, total)
            publication.publish()
        finally:
            publication.close()
        return self.store.open_snapshot(snapshot.workspace_id, snapshot.id)
