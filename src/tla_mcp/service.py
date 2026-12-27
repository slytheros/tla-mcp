"""Shared workspace operations for both delivery interfaces."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import cached_property
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any

from tla_mcp.domain import (
    SCHEMA_VERSION,
    Completeness,
    CoverageDetails,
    Diagnostic,
    DiagnosticCode,
    QueryCoverage,
    QueryPage,
    ResolutionContext,
    Severity,
    Snapshot,
    Symbol,
    TraversalItem,
    WorkspaceConfig,
    combined_coverage,
)
from tla_mcp.index import InputChanges, ProgressCallback, SemanticIndex
from tla_mcp.job_service import CANCEL_TIMEOUT, JobService
from tla_mcp.proof_context import LemmaCandidate, ProofContextItem, ProofQueries
from tla_mcp.queries import SemanticQueries, _bound
from tla_mcp.refresh import RefreshQueue
from tla_mcp.verification_policy import JobStatus, VerificationRequest
from tla_mcp.workspace import capture_workspace


def _unindexed(modules: list[tuple[str, str]] | tuple[tuple[str, str], ...]) -> list[dict[str, Any]]:
    return [{"context_id": key, "path": path, "status": "unindexed", "changed_inputs": [], "snapshot_id": None}
            for key, path in modules]


def _symbol(symbol: Symbol) -> dict[str, Any]:
    return {**asdict(symbol), 'id': symbol.id, 'qualified_name': symbol.qualified_name}


def _item(item: Symbol | TraversalItem | ProofContextItem | LemmaCandidate | dict) -> dict[str, Any]:
    if isinstance(item, dict):
        return item
    if isinstance(item, Symbol):
        return _symbol(item)
    if isinstance(item, (ProofContextItem, LemmaCandidate)):
        return {**asdict(item), 'symbol': _symbol(item.symbol)}
    return {'edge': asdict(item.edge), 'source': _symbol(item.source),
            'target': _symbol(item.target), 'distance': item.distance}


@dataclass
class Response:
    """Versioned JSON envelope for CLI and MCP responses."""

    snapshot_id: str | None
    workspace_id: str
    current_snapshot_id: str | None
    completeness: Completeness
    items: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: str | None = None
    context_ids: list[str] = field(default_factory=list)
    context_coverage: list[tuple[str, Completeness]] = field(default_factory=list)
    page_truncated: bool = False
    depth_truncated: bool = False
    stale: bool | None = False
    schema_version: int = SCHEMA_VERSION
    coverage_details: dict[str, CoverageDetails] = field(default_factory=dict)
    query_coverage: QueryCoverage | None = None
    module_freshness: list[dict[str, Any]] = field(default_factory=list)
    absence: str | None = None
    refresh_state: str | None = None


@dataclass(frozen=True)
class _CurrentInputs:
    snapshot_id: str | None
    modules: tuple[tuple[str, str], ...] = ()
    diagnostic: Diagnostic | None = None
    snapshot: Snapshot | None = None
    contexts: tuple[ResolutionContext, ...] = ()


class WorkspaceOperations:
    """Bind both transports to the same approved workspace and query semantics."""

    def __init__(self, config: WorkspaceConfig, store, index: SemanticIndex, jobs: Callable[[], JobService],
                 *, config_loader: Callable[[], WorkspaceConfig] | None = None):
        self.config = config
        self.config_loader = config_loader
        self.store = store
        self.index = index
        self.queries = SemanticQueries(store)
        self.proofs = ProofQueries(store)
        self._jobs = jobs
        self._cancel_capture = Lock()
        self._refresh_queue: RefreshQueue | None = None

    def enable_background_refresh(self) -> None:
        if self.config.execution_limits.enabled and self._refresh_queue is None:
            self._refresh_queue = RefreshQueue(self.index, self.config, self._check_config)

    def close(self) -> None:
        if self._refresh_queue:
            self._refresh_queue.close()
            self._refresh_queue = None

    @cached_property
    def jobs(self) -> JobService:
        return self._jobs()

    def submit_verification(self, tool: str, target: str, configuration: str | None = None,
                            snapshot_id: str | None = None, timeout_seconds: int | None = None,
                            memory_mib: int | None = None, workers: int = 1, proof: str | None = None) -> Response:
        self._check_config()
        request = VerificationRequest(snapshot_id, tool, target, configuration, timeout_seconds, memory_mib, workers,
                                      proof)
        return self.get_job_status(self.jobs.submit(request))

    def get_job_status(self, job_id: str) -> Response:
        return self._job_response(self.jobs.job_status(job_id), self._current())

    def _job_response(self, status: JobStatus, current: _CurrentInputs) -> Response:
        job = status.job
        diagnostics = []
        if status.stop_requested and not job.result:
            diagnostics.append(Diagnostic("cancellation_pending", Severity.INFO,
                                          "Cancellation was recorded. Check job status for cleanup completion."))
        if status.poll_failed:
            diagnostics.append(Diagnostic(
                "cancellation_status_unavailable", Severity.WARNING,
                "Cancellation was recorded, but the latest job status could not be read from the database.",
            ))
        if status.recovery_required:
            diagnostics.append(Diagnostic("recovery_required", Severity.WARNING,
                                          "Monitor ownership is unconfirmed. The reservation is retained."))
        response = self._response(current, QueryPage(
            job.request.snapshot_id, (), tuple(diagnostics),
            Completeness.COMPLETE if job.result else Completeness.PARTIAL))
        response.items = [asdict(job)]
        return response

    def cancel_job(self, job_id: str) -> Response:
        deadline = monotonic() + CANCEL_TIMEOUT
        status = self.jobs.cancel_status(job_id, deadline)
        current = _CurrentInputs(None, diagnostic=Diagnostic(
            "freshness_unavailable", Severity.WARNING, "Workspace freshness is unavailable within the cancel deadline."
        ))
        # Preserve freshness on ordinary terminal responses without letting a
        # slow filesystem delay cancellation or create unlimited capture threads.
        if status.job.result and monotonic() < deadline and self._cancel_capture.acquire(blocking=False):
            ready = Event()
            captured = []

            def capture():
                try:
                    captured.append(self._current())
                finally:
                    self._cancel_capture.release()
                    ready.set()

            try:
                Thread(target=capture, daemon=True).start()
            except RuntimeError:
                self._cancel_capture.release()
                return self._job_response(status, current)
            if ready.wait(max(0, deadline - monotonic())) and captured:
                current = captured[0]
        return self._job_response(status, current)

    def get_obligations(self, job_id: str, limit: int = 50, cursor: str | None = None) -> Response:
        return self._response(self._current(), self.jobs.obligations(job_id, limit, cursor))

    def get_evidence(self, snapshot_id: str, target: str, limit: int = 50, cursor: str | None = None) -> Response:
        current = self._current()
        page = self.jobs.evidence_page(snapshot_id, target, limit, cursor, current.snapshot)
        return self._response(current, page)

    def get_counterexample(self, job_id: str, limit: int = 50, cursor: str | None = None) -> Response:
        response = self.get_job_status(job_id)
        prefix = f"{job_id}.{response.snapshot_id}.{limit}"
        offset = 0
        if cursor is not None:
            identity, _, position = cursor.rpartition(".")
            if identity != prefix or not position.isascii() or not position.isdigit():
                raise ValueError("Invalid counterexample cursor")
            offset = int(position)
        items, end = self.jobs.counterexample(job_id, offset, limit)
        response.items = [{"job_id": job_id, **item} for item in items]
        response.next_cursor = f"{prefix}.{end}" if end is not None else None
        response.page_truncated = end is not None
        return response

    def _check_config(self) -> None:
        if self.config_loader is not None and self.config_loader() != self.config:
            raise ValueError('Workspace configuration changed; restart using the approved launch arguments')

    def _current(self) -> _CurrentInputs:
        try:
            self._check_config()
            contexts, snapshot = capture_workspace(self.config)
            return _CurrentInputs(snapshot.id, tuple((c.id, c.root_module) for c in contexts),
                                  snapshot=snapshot, contexts=contexts)
        except (ValueError, OSError) as exc:
            return _CurrentInputs(None, diagnostic=Diagnostic('freshness_unavailable', Severity.WARNING, str(exc)))

    def _response(self, current: _CurrentInputs, page: QueryPage, *, concise: bool = False,
                  pinned: bool = False, context_id: str | None = None) -> Response:
        stale = page.snapshot_id != current.snapshot_id if current.snapshot_id is not None else None
        diagnostics = list(page.diagnostics)
        query = page.query_coverage
        freshness = []
        if page.context_ids or query:
            freshness = self._freshness(current, page, pinned, context_id)
            if not pinned and current.snapshot is not None:
                stale = any(m["status"] in ("stale", "unindexed", "pending") for m in freshness)
                if not stale and any(m["status"] == "unavailable" for m in freshness):
                    stale = None
            if query and any(m["status"] != "current" for m in freshness):
                reasons = {m["status"] for m in freshness if m["status"] != "current"}
                query = replace(query, status="unknown", reasons=tuple(sorted(set(query.reasons) | reasons)))
        if query and stale is not False and not pinned:
            reason = 'stale_snapshot' if stale else 'freshness_unavailable'
            query = replace(query, status='unknown', reasons=(*query.reasons, reason))
        if concise and query:
            # The summary carries the relevant gaps. Retain actionable query diagnostics.
            diagnostics = [d for d in diagnostics if d.code not in DiagnosticCode and d.code != 'context_scope'
                           or d.severity == Severity.ERROR]
        if current.diagnostic is not None:
            diagnostics.append(current.diagnostic)
        elif stale and page.snapshot_id != current.snapshot_id:
            diagnostics.append(Diagnostic('stale_snapshot', Severity.WARNING,
                                          'The selected snapshot differs from current workspace inputs.'))
        items = [_item(item) for item in page.items]
        by_context = {m["context_id"]: m for m in freshness}
        for item in items:
            symbol = item.get("symbol", item.get("source", item))
            module = by_context.get(symbol.get("context_id"))
            if module is None:
                continue
            source_id = page.previous_snapshots.get(module["context_id"], page.snapshot_id)
            item["snapshot_id"] = source_id
            item["stale"] = module["status"] in ("stale", "pending")
            if item["stale"]:
                item["warning"] = f"Stale match from {module['path']}. Refresh this module before relying on it."
            elif module["status"] == "unavailable":
                item["stale"] = None
                item["warning"] = f"Freshness unavailable for {module['path']}."
        absence = None
        if query and query.operation in ("search", "definition") and not items:
            absence = "absent" if query.status == "complete" and page.completeness == Completeness.COMPLETE else "unknown"
        response = Response(page.snapshot_id, self.store.workspace_id, current.snapshot_id, page.completeness,
                        items, [asdict(d) for d in diagnostics], page.next_cursor,
                        list(page.context_ids), list(page.context_coverage), page.page_truncated,
                        page.depth_truncated, stale, coverage_details={} if concise else page.coverage_details,
                        query_coverage=query, module_freshness=freshness, absence=absence)
        if freshness:
            self._refresh_status(response)
        return response

    def _refresh_status(self, response: Response) -> None:
        if not self.config.execution_limits.enabled:
            response.refresh_state = "disabled"
            if response.stale or response.snapshot_id is None:
                response.diagnostics.append(asdict(Diagnostic(
                    "refresh_disabled", Severity.WARNING, "Local execution is disabled. Enable it to refresh the index."
                )))
        elif self._refresh_queue:
            response.refresh_state, error = self._refresh_queue.status()
            if error:
                response.diagnostics.append(asdict(Diagnostic("refresh_failed", Severity.ERROR, error)))
        if response.refresh_state is None and any(m["status"] == "pending" for m in response.module_freshness):
            response.refresh_state = "pending"

    def _freshness(self, current: _CurrentInputs, page: QueryPage, pinned: bool,
                   context_id: str | None) -> list[dict[str, Any]]:
        """Compare the queried generation, including its import closures, with the live capture."""
        selected, cache = self.store.read_cache(self.store.workspace_id, page.snapshot_id)
        changes = None
        if not pinned and current.snapshot and current.snapshot != selected:
            changes = InputChanges(self.config, selected, current.snapshot)
        contexts = {c.id: c for c in current.contexts}
        ids = set(page.context_ids)
        if not pinned and context_id is None:
            ids.update(contexts)
        modules = []
        for key in sorted(ids):
            entry = cache.get(key)
            context = contexts.get(key)
            path = entry.root_module if entry else context.root_module
            changed = set()
            status = "current"
            if entry is None:
                status = "unindexed"
            elif key in page.pending_contexts:
                status = "pending"
            elif not pinned and current.snapshot is None:
                status = "unavailable"
            elif not pinned and context is None:
                status = "stale"
                changed.add(path)
            elif changes:
                changed = changes.affected(context, entry)
                if changed:
                    status = "stale"
            if status == "current" and (not entry.input_digests or entry.completeness == Completeness.UNAVAILABLE):
                status = "unavailable"
            modules.append({"path": path, "context_id": key, "status": status,
                            "changed_inputs": sorted(changed), "snapshot_id": selected.id if entry else None})
        return modules

    def workspace_status(self, snapshot_id: str | None = None) -> Response:
        current = self._current()
        try:
            selected = self.store.open_snapshot(self.store.workspace_id, snapshot_id)
        except KeyError:
            if snapshot_id is not None:
                raise ValueError('Unknown snapshot for approved workspace') from None
            diagnostics = [Diagnostic('index_missing', Severity.INFO, 'Refresh the index before querying.')]
            if current.diagnostic is not None:
                diagnostics.append(current.diagnostic)
            response = Response(None, self.store.workspace_id, current.snapshot_id, Completeness.UNAVAILABLE,
                                diagnostics=[asdict(d) for d in diagnostics], stale=None)
            modules = current.modules
            response.module_freshness = _unindexed(modules)
            self._refresh_status(response)
        else:
            with self.store.open_query(selected.id) as reader:
                ids = tuple(key for key, _ in reader.contexts)
                completeness = combined_coverage(status for _, status in reader.contexts)
                page = QueryPage(selected.id, (), reader.diagnostics(ids), completeness,
                                 context_ids=ids, context_coverage=reader.contexts,
                                 coverage_details=reader.coverage_details, pending_contexts=reader.pending_contexts)
                response = self._response(current, page, pinned=snapshot_id is not None)
                modules = reader.context_modules
        response.items = [{'context_id': key, 'root_module': module} for key, module in modules]
        return response

    def refresh_index(self, module: str | None = None, *, progress: ProgressCallback | None = None) -> Response:
        self._check_config()
        if self._refresh_queue:
            snapshot = self._refresh_queue.refresh(module, progress)
        else:
            snapshot = self.index.refresh(self.config, progress=progress, module=module)
        if progress is not None:
            progress("Checking published index", 0, 0)
        return self.workspace_status(snapshot.id)

    def _snapshot(self, snapshot_id: str | None, *, allow_missing: bool = False) -> tuple[str, _CurrentInputs]:
        current = self._current()
        try:
            selected = self.store.open_snapshot(self.store.workspace_id, snapshot_id)
        except KeyError:
            if snapshot_id is not None:
                raise ValueError('No matching snapshot for approved workspace') from None
            if self._refresh_queue and current.snapshot_id:
                self._refresh_queue.schedule(current.snapshot_id)
            if allow_missing:
                return "", current
            raise ValueError('No index for approved workspace; refresh the index first') from None
        if (snapshot_id is None and self._refresh_queue and current.snapshot_id
                and (selected.id != current.snapshot_id or self.store.has_pending(selected.id))):
            self._refresh_queue.schedule(current.snapshot_id)
        return selected.id, current

    def search_symbols(self, text: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: int = 50, cursor: str | None = None, *, concise: bool = False) -> Response:
        _bound(limit, 200, 'limit')
        if not text.strip():
            raise ValueError('Search text must not be empty')
        selected, current = self._snapshot(snapshot_id, allow_missing=True)
        if selected:
            try:
                page = self.queries.search(selected, text, limit, cursor, context_id=context_id,
                                           live=snapshot_id is None)
            except KeyError:
                if snapshot_id is not None or context_id not in dict(current.modules):
                    raise
            else:
                return self._response(current, page, concise=concise, pinned=snapshot_id is not None,
                                      context_id=context_id)
        if cursor is not None:
            raise ValueError("Invalid cursor for an unindexed search")
        modules = [(key, path) for key, path in current.modules if context_id is None or key == context_id]
        if context_id is not None and not modules:
            raise KeyError(context_id)
        diagnostics = [Diagnostic("index_missing", Severity.INFO, "Refresh the unindexed modules before searching.")]
        if current.diagnostic:
            diagnostics.append(current.diagnostic)
        response = Response(selected or None, self.store.workspace_id, current.snapshot_id, Completeness.UNAVAILABLE,
                            diagnostics=[asdict(d) for d in diagnostics], stale=bool(selected) or None,
                            query_coverage=QueryCoverage("search", text, "unknown", reasons=("unindexed",)),
                            absence="unknown", module_freshness=_unindexed(modules))
        self._refresh_status(response)
        return response

    def get_definition(self, selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: int = 50, cursor: str | None = None, *, concise: bool = False) -> Response:
        selected, current = self._snapshot(snapshot_id)
        page = self.queries.definition(selected, selector, context_id, limit=limit, cursor=cursor)
        return self._response(current, page, concise=concise, pinned=snapshot_id is not None, context_id=context_id)

    def _graph(self, operation: str, selector: str, snapshot_id: str | None, context_id: str | None,
               depth: int, limit: int, cursor: str | None, *, concise: bool, edge_kind: str | None = None) -> Response:
        selected, current = self._snapshot(snapshot_id)
        page = self.queries.navigate(selected, selector, operation, context_id, depth, limit, cursor,
                                     edge_kind=edge_kind)
        return self._response(current, page, concise=concise, pinned=snapshot_id is not None, context_id=context_id)

    def get_references(self, selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: int = 50, cursor: str | None = None, *, concise: bool = False) -> Response:
        return self._graph('references', selector, snapshot_id, context_id, 1, limit, cursor, concise=concise)

    def get_dependencies(self, selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                         depth: int = 2, limit: int = 50, cursor: str | None = None, *,
                         edge_kind: str | None = None, concise: bool = False) -> Response:
        return self._graph('dependencies', selector, snapshot_id, context_id, depth, limit, cursor,
                           concise=concise, edge_kind=edge_kind)

    def analyse_impact(self, selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       depth: int = 2, limit: int = 50, cursor: str | None = None, *, concise: bool = False) -> Response:
        return self._graph('impact', selector, snapshot_id, context_id, depth, limit, cursor, concise=concise)

    def get_proof_context(self, target: str, snapshot_id: str | None = None, context_id: str | None = None,
                          limit: int = 50, cursor: str | None = None, job_id: str | None = None) -> Response:
        result = self.jobs.proof_result(job_id) if job_id is not None else None
        if result:
            if snapshot_id is not None and snapshot_id != result.snapshot_id:
                raise ValueError("The proof job belongs to a different snapshot")
            snapshot_id = result.snapshot_id
        selected, current = self._snapshot(snapshot_id)
        records = self.jobs.proof_records(result) if result else ()
        page = self.proofs.context(selected, target, context_id, limit=limit, cursor=cursor,
                                   job_id=job_id, obligations=records)
        response = self._response(current, page, pinned=snapshot_id is not None, context_id=context_id)
        if result and not result.evidence["complete"]:
            response.completeness = Completeness.PARTIAL
            response.diagnostics.extend(asdict(Diagnostic("tlapm_report", Severity.WARNING, message))
                                        for message in result.diagnostics)
        return response

    def find_lemmas(self, goal: str, snapshot_id: str | None = None, context_id: str | None = None,
                    limit: int = 50, cursor: str | None = None) -> Response:
        selected, current = self._snapshot(snapshot_id)
        page = self.proofs.find_lemmas(selected, goal, context_id, limit, cursor)
        return self._response(current, page, pinned=snapshot_id is not None, context_id=context_id)
