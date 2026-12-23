"""Snapshot-scoped semantic lookup and graph navigation."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import replace
from hashlib import sha256
from typing import Protocol

from tla_mcp.domain import (
    Completeness,
    Diagnostic,
    Edge,
    EdgeKind,
    ProofOutline,
    Provenance,
    QueryPage,
    Severity,
    Symbol,
    TraversalItem,
)


class QueryReader(Protocol):
    """Read-only operations within a single published generation."""

    contexts: tuple[tuple[str, Completeness], ...]

    def diagnostics(self, context_ids: tuple[str, ...]) -> tuple[Diagnostic, ...]: ...

    def lookup(self, selector: str, context_id: str | None) -> tuple[Symbol, ...]: ...

    def search(self, text: str, context_id: str | None, limit: int, offset: int) -> tuple[Symbol, ...]: ...

    def adjacent(self, context_id: str, symbol_id: str, direction: str) -> Iterator[Edge]: ...

    def symbols(self, context_id: str, ids: set[str]) -> dict[str, Symbol]: ...

    def proof_outlines(self, context_id: str) -> tuple[ProofOutline, ...]: ...

    def module_assumptions(self, symbol: Symbol) -> tuple[Symbol, ...]: ...

    def lemma_candidates(self, goal: str, context_id: str | None) -> Iterator[tuple[Symbol, set[str], bool]]: ...


class QueryStore(Protocol):
    def open_query(self, snapshot_id: str) -> AbstractContextManager[QueryReader]: ...


def _bound(value: int, maximum: int, name: str) -> None:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f'{name} must be an integer between 1 and {maximum}')


def _context_ids(reader: QueryReader, context_id: str | None) -> tuple[str, ...]:
    ids = tuple(key for key, _ in reader.contexts)
    if context_id is None:
        return ids
    if context_id not in ids:
        raise KeyError(context_id)
    return (context_id,)


def _fingerprint(snapshot_id: str, reader: QueryReader, *parameters: object) -> str:
    # A same-input retry can improve coverage and change graph contents. The
    # store retains equal-coverage batches, so this vector identifies the revision.
    payload = json.dumps((snapshot_id, reader.contexts, parameters), separators=(',', ':'))
    return sha256(payload.encode()).hexdigest()


def _offset(cursor: str | None, fingerprint: str) -> int:
    if cursor is None:
        return 0
    try:
        identity, offset = json.loads(base64.b64decode(cursor, altchars=b'-_', validate=True))
        if identity != fingerprint or type(offset) is not int or not 0 < offset <= 2**63 - 1:
            raise ValueError
    except (ValueError, TypeError, UnicodeError, binascii.Error, OverflowError):
        raise ValueError('Invalid cursor for this query and published snapshot') from None
    return offset


def _cursor(fingerprint: str, offset: int) -> str:
    return base64.urlsafe_b64encode(json.dumps((fingerprint, offset)).encode()).decode()


def _page[T](
    snapshot_id: str, reader: QueryReader, context_ids: tuple[str, ...], items: tuple[T, ...],
    limit: int, offset: int, fingerprint: str, extra: tuple[Diagnostic, ...] = (), *, depth_truncated: bool = False,
) -> QueryPage[T]:
    selected = set(context_ids)
    context_coverage = tuple((key, status) for key, status in reader.contexts if key in selected)
    statuses = {status for _, status in context_coverage}
    completeness = next(iter(statuses)) if len(statuses) == 1 else Completeness.PARTIAL
    if not statuses:
        completeness = Completeness.COMPLETE
    more = len(items) > limit
    diagnostics = reader.diagnostics(context_ids) + extra
    if more:
        diagnostics += (Diagnostic('page_limit', Severity.INFO, 'More results are available using next_cursor.'),)
    if depth_truncated:
        diagnostics += (Diagnostic('depth_limit', Severity.INFO, 'Additional edges exist beyond the requested depth.'),)
    return QueryPage(
        snapshot_id, items[:limit], diagnostics, completeness,
        next_cursor=_cursor(fingerprint, offset + limit) if more else None,
        context_ids=context_ids, context_coverage=context_coverage,
        page_truncated=more, depth_truncated=depth_truncated,
    )


class SemanticQueries:
    """Application queries shared by the CLI and MCP transports."""

    def __init__(self, store: QueryStore):
        self.store = store

    def search(self, snapshot_id: str, text: str, limit: int = 50, cursor: str | None = None, *,
               context_id: str | None = None) -> QueryPage[Symbol]:
        _bound(limit, 200, 'limit')
        text = text.strip()
        if not text:
            raise ValueError('Search text must not be empty')
        with self.store.open_query(snapshot_id) as reader:
            contexts = _context_ids(reader, context_id)
            fingerprint = _fingerprint(snapshot_id, reader, 'search', text, context_id, limit)
            offset = _offset(cursor, fingerprint)
            items = reader.search(text, context_id, limit + 1, offset)
            return _page(snapshot_id, reader, contexts, items, limit, offset, fingerprint)

    def definition(self, snapshot_id: str, selector: str, context_id: str | None = None, *,
                   limit: int = 50, cursor: str | None = None) -> QueryPage[Symbol]:
        _bound(limit, 200, 'limit')
        if not selector:
            raise ValueError('Selector must not be empty')
        with self.store.open_query(snapshot_id) as reader:
            contexts = _context_ids(reader, context_id)
            fingerprint = _fingerprint(snapshot_id, reader, 'definition', selector, context_id, limit)
            offset = _offset(cursor, fingerprint)
            matches = reader.lookup(selector, context_id)
            return _page(snapshot_id, reader, contexts, matches[offset:], limit, offset, fingerprint,
                         _match_diagnostics(matches))

    def traverse(self, snapshot_id: str, symbol_id: str, direction: str, depth: int = 2, limit: int = 50,
                 cursor: str | None = None) -> QueryPage[TraversalItem]:
        return self._traverse(snapshot_id, symbol_id, direction, depth, limit, cursor, 'traverse')

    def impact(self, snapshot_id: str, symbol_id: str, depth: int = 2, limit: int = 50,
               cursor: str | None = None) -> QueryPage[TraversalItem]:
        return self._traverse(snapshot_id, symbol_id, 'reverse', depth, limit, cursor, 'impact')

    def _traverse(self, snapshot_id: str, symbol_id: str, direction: str, depth: int, limit: int,
                  cursor: str | None, operation: str) -> QueryPage[TraversalItem]:
        _bound(depth, 8, 'depth')
        _bound(limit, 200, 'limit')
        if direction not in ('forward', 'reverse'):
            raise ValueError('direction must be forward or reverse')
        with self.store.open_query(snapshot_id) as reader:
            fingerprint = _fingerprint(snapshot_id, reader, operation, symbol_id, direction, depth, limit)
            offset = _offset(cursor, fingerprint)
            matches = tuple(s for s in reader.lookup(symbol_id, None) if s.id == symbol_id)
            if len(matches) != 1 or matches[0].context_id is None:
                raise ValueError('Expected a unique symbol ID in the selected snapshot')
            return _traversal_page(snapshot_id, reader, matches[0], direction, depth, limit, offset,
                                   fingerprint)

    def navigate(self, snapshot_id: str, selector: str, operation: str, context_id: str | None = None,
                 depth: int = 2, limit: int = 50, cursor: str | None = None) -> QueryPage:
        """Resolve and traverse within one published generation, or return candidates."""
        _bound(depth, 8, 'depth')
        _bound(limit, 200, 'limit')
        if not selector:
            raise ValueError('Selector must not be empty')
        if operation not in ('references', 'dependencies', 'impact'):
            raise ValueError('Unknown navigation operation')
        if operation == 'references' and depth != 1:
            raise ValueError('References are a direct query with depth 1')
        with self.store.open_query(snapshot_id) as reader:
            contexts = _context_ids(reader, context_id)
            fingerprint = _fingerprint(snapshot_id, reader, 'navigate', operation, selector, context_id, depth, limit)
            offset = _offset(cursor, fingerprint)
            matches = reader.lookup(selector, context_id)
            if len(matches) != 1:
                return _page(snapshot_id, reader, contexts, matches[offset:], limit, offset, fingerprint,
                             _match_diagnostics(matches))
            direction = 'forward' if operation == 'dependencies' else 'reverse'
            return _traversal_page(snapshot_id, reader, matches[0], direction, depth, limit, offset, fingerprint,
                                   references_only=operation == 'references')


def _match_diagnostics(matches: tuple[Symbol, ...]) -> tuple[Diagnostic, ...]:
    if len(matches) > 1:
        return (Diagnostic('ambiguous_selector', Severity.WARNING,
                           'Multiple definitions match; select a symbol ID or context.'),)
    if not matches:
        return (Diagnostic('symbol_not_found', Severity.INFO, 'No matching definition was indexed.'),)
    return ()


def _traversal_page(snapshot_id: str, reader: QueryReader, symbol: Symbol, direction: str, depth: int,
                    limit: int, offset: int, fingerprint: str, *, references_only: bool = False) -> QueryPage:
    context = symbol.context_id
    if context is None:
        raise ValueError('Symbol has no resolution context')
    items, truncated, uncertain = _walk(reader, context, symbol.id, direction, depth, offset, limit,
                                       references_only=references_only)
    diagnostics = (Diagnostic('context_scope', Severity.INFO,
                              'Traversal covers only the selected symbol resolution context.'),)
    if uncertain:
        diagnostics += (Diagnostic('uncertain_dependencies', Severity.WARNING,
                                   'Reachable dependencies include conservative or heuristic relationships.'),)
    return _page(snapshot_id, reader, (context,), items, limit, offset, fingerprint, diagnostics,
                 depth_truncated=truncated)


def _walk(reader: QueryReader, context: str, origin: str, direction: str, depth: int, offset: int,
          limit: int, *, references_only: bool = False) -> tuple[tuple[TraversalItem, ...], bool, bool]:
    # Visit nodes at their shortest distance, preserving distinct reference
    # occurrences and edge kinds even when their endpoints have been visited.
    frontier = [origin]
    seen_nodes = {origin}
    seen_edges = set()
    items = []
    uncertain = False
    for distance in range(1, depth + 1):
        following = []
        for current in frontier:
            for edge in reader.adjacent(context, current, direction):
                if edge in seen_edges or (references_only and edge.kind == EdgeKind.CONTAINS):
                    continue
                seen_edges.add(edge)
                neighbor = edge.target_id if direction == 'forward' else edge.source_id
                if neighbor not in seen_nodes:
                    seen_nodes.add(neighbor)
                    following.append(neighbor)
                # Containment is a structural fact. Its dependency implication
                # is conservative (e.g. a module may be affected by a member).
                if edge.kind == EdgeKind.CONTAINS and edge.provenance == Provenance.RESOLVED:
                    edge = replace(edge, provenance=Provenance.CONSERVATIVE)
                uncertain |= edge.provenance != Provenance.RESOLVED
                if offset < len(seen_edges) <= offset + limit + 1:
                    items.append((edge, distance))
        frontier = following
        if not frontier:
            break
    truncated = not references_only and any(edge not in seen_edges for current in frontier
                    for edge in reader.adjacent(context, current, direction))
    # Resolve declaration payloads only for the page being returned. All other
    # graph exploration needs just the compact edge records and their IDs.
    symbols = reader.symbols(context, {identity for edge, _ in items for identity in (edge.source_id, edge.target_id)})
    results = tuple(TraversalItem(edge, symbols[edge.source_id], symbols[edge.target_id], distance)
                    for edge, distance in items)
    return results, truncated, uncertain
