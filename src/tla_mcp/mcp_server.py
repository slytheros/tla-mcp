"""MCP 2.x stdio tools for a single launch-approved workspace."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from tla_mcp.service import Response, WorkspaceOperations

Limit = Annotated[int, Field(strict=True, ge=1, le=200)]
Depth = Annotated[int, Field(strict=True, ge=1, le=8)]
Budget = Annotated[int, Field(strict=True, ge=1)]


def _invoke[**P](operation: Callable[P, Response], *args: P.args, **kwargs: P.kwargs) -> Response:
    try:
        return operation(*args, **kwargs)
    except (ValueError, KeyError, OSError) as exc:
        raise ToolError(str(exc)) from exc


def create_server(service: WorkspaceOperations) -> MCPServer:
    @asynccontextmanager
    async def lifespan(_server):
        service.enable_background_refresh()
        try:
            yield
        finally:
            service.close()

    server = MCPServer('tla-mcp', lifespan=lifespan)

    @server.tool()
    def workspace_status(snapshot_id: str | None = None) -> Response:
        """Inspect published index coverage, current inputs and resolution contexts."""
        return _invoke(service.workspace_status, snapshot_id)

    @server.tool()
    def refresh_index(module: str | None = None) -> Response:
        """Refresh all changed modules or prioritize a workspace-relative .tla path and its dependents."""
        return _invoke(service.refresh_index, module)

    @server.tool()
    def search_symbols(text: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None, concise: bool = False) -> Response:
        """Search symbols. Live queries trigger refresh and label stale matches with their source snapshot."""
        return _invoke(service.search_symbols, text, snapshot_id, context_id, limit, cursor, concise=concise)

    @server.tool()
    def get_definition(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None, concise: bool = False) -> Response:
        """Find definitions by symbol ID or qualified name, returning ambiguous candidates."""
        return _invoke(service.get_definition, selector, snapshot_id, context_id, limit, cursor, concise=concise)

    @server.tool()
    def get_references(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None, concise: bool = False) -> Response:
        """Find direct incoming reference, citation and related semantic edges."""
        return _invoke(service.get_references, selector, snapshot_id, context_id, limit, cursor, concise=concise)

    @server.tool()
    def get_dependencies(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                         depth: Depth = 2, limit: Limit = 50, cursor: str | None = None,
                         edge_kind: Literal["cites", "expands", "references"] | None = None,
                         concise: bool = False) -> Response:
        """Explore bounded outgoing dependencies in the selected resolution context."""
        return _invoke(service.get_dependencies, selector, snapshot_id, context_id, depth, limit, cursor, edge_kind=edge_kind, concise=concise)

    @server.tool()
    def analyse_impact(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       depth: Depth = 2, limit: Limit = 50, cursor: str | None = None, concise: bool = False) -> Response:
        """Explore bounded reverse dependencies in the selected resolution context."""
        return _invoke(service.analyse_impact, selector, snapshot_id, context_id, depth, limit, cursor, concise=concise)

    @server.tool()
    def get_proof_context(target: str, snapshot_id: str | None = None, context_id: str | None = None,
                          limit: Limit = 50, cursor: str | None = None, job_id: str | None = None) -> Response:
        """Recover proof context and, with a TLAPM job ID, the corresponding obligation hypotheses."""
        return _invoke(service.get_proof_context, target, snapshot_id, context_id, limit, cursor, job_id)

    @server.tool()
    def find_lemmas(goal: str, snapshot_id: str | None = None, context_id: str | None = None,
                    limit: Limit = 50, cursor: str | None = None) -> Response:
        """Rank indexed theorem candidates heuristically for a formula or search text."""
        return _invoke(service.find_lemmas, goal, snapshot_id, context_id, limit, cursor)

    @server.tool()
    def submit_verification(tool: Literal["tlc", "sany", "tlapm"], target: str, configuration: str | None = None,
                            snapshot_id: str | None = None, timeout_seconds: Budget | None = None,
                            memory_mib: Budget | None = None, workers: Budget = 1, proof: str | None = None) -> Response:
        """Check a workspace .tla file. TLC requires a .cfg. TLAPM accepts an indexed theorem or step as proof."""
        return _invoke(service.submit_verification, tool, target, configuration, snapshot_id,
                       timeout_seconds, memory_mib, workers, proof)

    @server.tool()
    def get_job_status(job_id: str) -> Response:
        """Inspect the job state and its terminal verification result."""
        return _invoke(service.get_job_status, job_id)

    @server.tool()
    def cancel_job(job_id: str) -> Response:
        """Request cancellation. Check job status if cleanup is still pending after five seconds."""
        return _invoke(service.cancel_job, job_id)

    @server.tool()
    def get_counterexample(job_id: str, limit: Limit = 50, cursor: str | None = None) -> Response:
        """Read a page of the retained TLC counterexample in state order."""
        return _invoke(service.get_counterexample, job_id, limit, cursor)

    @server.tool()
    def get_evidence(snapshot_id: str, target: str, limit: Limit = 50, cursor: str | None = None) -> Response:
        """Read verification history, artifact identities and freshness for a workspace-relative module."""
        return _invoke(service.get_evidence, snapshot_id, target, limit, cursor)

    @server.tool()
    def get_obligations(job_id: str, limit: Limit = 50, cursor: str | None = None) -> Response:
        """Read a page of TLAPM obligations, including ordered backend attempts and their hypotheses."""
        return _invoke(service.get_obligations, job_id, limit, cursor)

    return server
