"""MCP 2.x stdio tools for a single launch-approved workspace."""
from __future__ import annotations

from collections.abc import Callable
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from tla_mcp.main import Response, WorkspaceService

Limit = Annotated[int, Field(strict=True, ge=1, le=200)]
Depth = Annotated[int, Field(strict=True, ge=1, le=8)]


def _invoke[**P](operation: Callable[P, Response], *args: P.args, **kwargs: P.kwargs) -> Response:
    try:
        return operation(*args, **kwargs)
    except (ValueError, KeyError, OSError) as exc:
        raise ToolError(str(exc)) from exc


def create_server(service: WorkspaceService) -> MCPServer:
    server = MCPServer('tla-mcp')

    @server.tool()
    def workspace_status() -> Response:
        """Inspect published index coverage, current inputs and resolution contexts."""
        return _invoke(service.workspace_status)

    @server.tool()
    def refresh_index() -> Response:
        """Refresh the semantic index using the toolchain approved at server launch."""
        return _invoke(service.refresh_index)

    @server.tool()
    def search_symbols(text: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None) -> Response:
        """Search indexed symbol names, statements and comments."""
        return _invoke(service.search_symbols, text, snapshot_id, context_id, limit, cursor)

    @server.tool()
    def get_definition(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None) -> Response:
        """Find definitions by symbol ID or qualified name, returning ambiguous candidates."""
        return _invoke(service.get_definition, selector, snapshot_id, context_id, limit, cursor)

    @server.tool()
    def get_references(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       limit: Limit = 50, cursor: str | None = None) -> Response:
        """Find direct incoming reference, citation and related semantic edges."""
        return _invoke(service.get_references, selector, snapshot_id, context_id, limit, cursor)

    @server.tool()
    def get_dependencies(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                         depth: Depth = 2, limit: Limit = 50, cursor: str | None = None) -> Response:
        """Explore bounded outgoing dependencies in the selected resolution context."""
        return _invoke(service.get_dependencies, selector, snapshot_id, context_id, depth, limit, cursor)

    @server.tool()
    def analyse_impact(selector: str, snapshot_id: str | None = None, context_id: str | None = None,
                       depth: Depth = 2, limit: Limit = 50, cursor: str | None = None) -> Response:
        """Explore bounded reverse dependencies in the selected resolution context."""
        return _invoke(service.analyse_impact, selector, snapshot_id, context_id, depth, limit, cursor)

    @server.tool()
    def get_proof_context(target: str, snapshot_id: str | None = None, context_id: str | None = None,
                          limit: Limit = 50, cursor: str | None = None) -> Response:
        """Recover source-level proof hierarchy, conservative hypotheses and explicit justifications."""
        return _invoke(service.get_proof_context, target, snapshot_id, context_id, limit, cursor)

    @server.tool()
    def find_lemmas(goal: str, snapshot_id: str | None = None, context_id: str | None = None,
                    limit: Limit = 50, cursor: str | None = None) -> Response:
        """Rank indexed theorem candidates heuristically for a formula or search text."""
        return _invoke(service.find_lemmas, goal, snapshot_id, context_id, limit, cursor)

    return server
