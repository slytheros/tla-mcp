from dataclasses import replace

import pytest

from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    CoverageGap,
    Diagnostic,
    Edge,
    EdgeKind,
    Provenance,
    SourceSpan,
    Symbol,
    SymbolKind,
    WorkspaceConfig,
)
from tla_mcp.queries import SemanticQueries
from tla_mcp.workspace import capture, discover


@pytest.fixture
def graph(tmp_path):
    for name in ('A', 'B'):
        (tmp_path / f'{name}.tla').write_text(name)
    config = WorkspaceConfig(tmp_path)
    contexts = discover(config)
    snapshot = capture(config, contexts)
    a, b = contexts
    symbols = tuple(
        Symbol(str(i), name, kind, name, module, context_id=context.id,
               span=SourceSpan(f'{module}.tla', 2, 1, 2, 4),
               statement=f'{name} == TRUE', comments='useful invariant' if name == 'Goal' else None)
        for i, (name, kind, module, context) in enumerate([
            ('Same', SymbolKind.OPERATOR, 'A', a), ('Goal', SymbolKind.THEOREM, 'A', a),
            ('Consumer', SymbolKind.THEOREM, 'A', a), ('Final', SymbolKind.THEOREM, 'A', a),
            ('Other', SymbolKind.OPERATOR, 'A', a), ('Same', SymbolKind.OPERATOR, 'B', b),
        ])
    )
    symbols = (replace(symbols[0], sid='first-same'), *symbols[1:-1], replace(symbols[-1], sid='second-same'))
    edges = (
        Edge('Goal', 'first-same', EdgeKind.CITES, span=SourceSpan('A.tla', 4, 2, 4, 6)),
        Edge('Goal', 'first-same', EdgeKind.EXPANDS),
        Edge('Consumer', 'Goal', EdgeKind.CITES),
        Edge('Final', 'Consumer', EdgeKind.CITES),
        Edge('first-same', 'Goal', EdgeKind.REFERENCES),
        Edge('Goal', 'Other', EdgeKind.REFERENCES, Provenance.CONSERVATIVE),
    )
    batches = (
        AnalysisBatch(a.id, snapshot.id, symbols[:-1], edges,
                      (Diagnostic('coverage', 'warning', 'Some bindings missing'),),
                      snapshot.source_digests, Completeness.PARTIAL),
        AnalysisBatch(b.id, snapshot.id, symbols[-1:], (), (), snapshot.source_digests, Completeness.COMPLETE),
    )
    store = SQLiteStore(config)
    store.replace_snapshot(snapshot, batches)
    return SemanticQueries(store), snapshot, a, b, store, batches


def test_ambiguous_lookup_preserves_context_and_source(graph):
    queries, snapshot, a, b, *_ = graph
    result = queries.definition(snapshot.id, 'Same')
    assert result.query_coverage.status == 'unknown'
    assert 'ambiguous_selector' in result.query_coverage.reasons
    assert {s.qualified_name for s in result.items} == {'A!Same', 'B!Same'}
    assert any(d.code == 'ambiguous_selector' for d in result.diagnostics)
    assert dict(result.context_coverage) == {a.id: Completeness.PARTIAL, b.id: Completeness.COMPLETE}
    (symbol,) = queries.definition(snapshot.id, 'Same', b.id).items
    assert symbol.id == 'second-same'
    assert symbol.span == SourceSpan('B.tla', 2, 1, 2, 4)
    assert queries.definition(snapshot.id, 'A!Same', a.id).items[0].statement == 'Same == TRUE'
    assert queries.definition(snapshot.id, 'second-same').items == (symbol,)
    assert queries.definition(snapshot.id, 'missing').items == ()


def test_evidence_scopes_forward_and_reverse_queries(graph):
    queries, snapshot, a, b, store, batches = graph
    old = queries.navigate(snapshot.id, "Other", "references", a.id, depth=1)
    assert old.query_coverage.status == "unknown"
    assert "scan_evidence_unavailable" in old.query_coverage.reasons
    gaps = (CoverageGap("dropped_reference", "Final", "Consumer", EdgeKind.CITES),
            CoverageGap("dropped_reference", "Goal", "Final", EdgeKind.CITES))
    store.replace_snapshot(snapshot, (replace(batches[0], graph_gaps=gaps, analysis_version=2),
                                      replace(batches[1], graph_gaps=(), analysis_version=2)))
    assert store.read_batch(snapshot.id, a.id).graph_gaps == gaps
    citation = queries.navigate(snapshot.id, "Goal", "dependencies", a.id, depth=1, edge_kind="cites")
    assert citation.query_coverage.status == "partial"
    assert citation.query_coverage.reasons == ("dropped_reference",)
    assert [item.edge.kind for item in citation.items] == [EdgeKind.CITES]
    expansion = queries.navigate(snapshot.id, "Goal", "dependencies", a.id, depth=1, edge_kind="expands")
    assert expansion.query_coverage.status == "complete"
    missing = queries.navigate(snapshot.id, "Final", "references", a.id, depth=1)
    assert not missing.items and missing.query_coverage.status == "partial"
    known = queries.navigate(snapshot.id, "second-same", "references", b.id, depth=1)
    assert not known.items and known.query_coverage.status == "complete"
    # A possible consumer need not appear anywhere in the observed reverse graph.
    skipped = replace(batches[1], graph_gaps=(CoverageGap("skipped_instance_body", "second-same"),),
                      analysis_version=3)
    store.replace_snapshot(snapshot, (batches[0], skipped))
    reverse = queries.navigate(snapshot.id, "second-same", "references", b.id, depth=1)
    assert not reverse.items and reverse.query_coverage.reasons == ("skipped_instance_body",)
    assert reverse.query_coverage.status == "partial"


def test_direct_edge_filter_is_bound_to_cursor(graph):
    queries, snapshot, a, *_ = graph
    page = queries.navigate(snapshot.id, "Goal", "dependencies", a.id, depth=1, limit=1)
    assert "page_limit" in page.query_coverage.reasons
    with pytest.raises(ValueError, match="cursor"):
        queries.navigate(snapshot.id, "Goal", "dependencies", a.id, depth=1, limit=1,
                         cursor=page.next_cursor, edge_kind="cites")
    with pytest.raises(ValueError, match="direct"):
        queries.navigate(snapshot.id, "Goal", "dependencies", a.id, depth=2, edge_kind="cites")


def test_search_ranking_and_cursor_binding(graph):
    queries, snapshot, _, _, store, batches = graph
    first = queries.search(snapshot.id, 'Same', limit=1)
    assert first.page_truncated and first.next_cursor
    second = queries.search(snapshot.id, 'Same', limit=1, cursor=first.next_cursor)
    assert second.items != first.items and not second.next_cursor
    assert [s.qualified_name for s in (*first.items, *second.items)] == ["A!Same", "B!Same"]
    assert "previous_page" in second.query_coverage.reasons
    assert [s.name for s in queries.search(snapshot.id, 'useful invariant').items] == ['Goal']
    assert queries.search(snapshot.id, '" OR *').items == ()
    with pytest.raises(ValueError, match='cursor'):
        queries.search(snapshot.id, 'Goal', limit=1, cursor=first.next_cursor)
    # A coverage upgrade within the same input snapshot invalidates old cursors.
    store.replace_snapshot(snapshot, (replace(batches[0], completeness=Completeness.COMPLETE), batches[1]))
    with pytest.raises(ValueError, match='cursor'):
        queries.search(snapshot.id, 'Same', limit=1, cursor=first.next_cursor)
    (store.config.root / 'A.tla').write_text('new version')
    newer = capture(store.config, discover(store.config))
    store.replace_snapshot(newer, tuple(replace(b, snapshot_id=newer.id, input_digests=newer.source_digests)
                                        for b in batches))
    with pytest.raises(ValueError, match='cursor'):
        queries.search(newer.id, 'Same', limit=1, cursor=first.next_cursor)


def test_traverse_distinguishes_citations_expansions_and_uncertainty(graph):
    queries, snapshot, *_ = graph
    result = queries.traverse(snapshot.id, 'Goal', 'forward', depth=8)
    direct = [item for item in result.items if item.edge.source_id == 'Goal']
    assert {(i.edge.kind, i.target.id) for i in direct} == {
        (EdgeKind.CITES, 'first-same'), (EdgeKind.EXPANDS, 'first-same'), (EdgeKind.REFERENCES, 'Other'),
    }
    assert len(result.items) == 4  # recursive edge terminates, still returned once
    assert any(i.edge.provenance == Provenance.CONSERVATIVE for i in direct)
    assert any(d.code == 'uncertain_dependencies' for d in result.diagnostics)
    assert next(i for i in direct if i.edge.kind == EdgeKind.CITES).edge.span == SourceSpan('A.tla', 4, 2, 4, 6)
    assert not result.depth_truncated


def test_reverse_impact_partial_and_bounds(graph):
    queries, snapshot, a, *_ = graph
    result = queries.impact(snapshot.id, 'Goal', depth=2)
    assert {(i.source.name, i.distance) for i in result.items} >= {('Consumer', 1), ('Final', 2)}
    assert result.completeness == Completeness.PARTIAL
    assert result.context_ids == (a.id,)
    bounded = queries.impact(snapshot.id, 'Goal', depth=1, limit=1)
    assert bounded.depth_truncated and bounded.page_truncated
    assert bounded.next_cursor
    page = queries.impact(snapshot.id, 'Goal', depth=1, limit=1, cursor=bounded.next_cursor)
    assert page.items != bounded.items and page.depth_truncated
    with pytest.raises(ValueError, match='cursor'):
        queries.impact(snapshot.id, 'Goal', depth=2, limit=1, cursor=bounded.next_cursor)


@pytest.mark.parametrize('depth,limit', [(0, 50), (9, 50), (2, 0), (2, 201)])
def test_invalid_bounds(graph, depth, limit):
    queries, snapshot, *_ = graph
    with pytest.raises(ValueError):
        queries.impact(snapshot.id, 'Goal', depth=depth, limit=limit)


def test_qualified_selector_takes_precedence_over_instance_short_name(graph):
    queries, _snapshot, _a, b, store, batches = graph
    instance = Symbol('99', 'instance-op', SymbolKind.OPERATOR, 'A!Same', 'B', context_id=b.id)
    upgraded = replace(batches[1], symbols=(*batches[1].symbols, instance))
    (store.config.root / 'B.tla').write_text('new version')
    newer = capture(store.config, discover(store.config))
    store.replace_snapshot(newer, tuple(replace(batch, snapshot_id=newer.id, input_digests=newer.source_digests)
                                        for batch in (batches[0], upgraded)))
    assert [s.qualified_name for s in queries.definition(newer.id, 'A!Same').items] == ['A!Same']
    assert [s.qualified_name for s in queries.definition(newer.id, 'A!Same', b.id).items] == ['B!A!Same']
