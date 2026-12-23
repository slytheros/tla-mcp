"""Proof queries against a persisted semantic generation."""
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    Edge,
    EdgeKind,
    ProofOutline,
    ProofStep,
    Symbol,
    SymbolKind,
    WorkspaceConfig,
)
from tla_mcp.proof_context import ProofQueries, _features, _formula
from tla_mcp.workspace import capture, discover


def test_nested_context_and_hypotheses(tmp_path):
    (tmp_path / 'M.tla').write_text('---- MODULE M ----\n====\n')
    config = WorkspaceConfig(tmp_path)
    contexts = discover(config)
    context, = contexts
    snapshot = capture(config, contexts)
    declarations = (
        ('T', SymbolKind.THEOREM, 'THEOREM T == ASSUME P PROVE Q'),
        ('<1>a', SymbolKind.PROOF_STEP, 'P'),
        ('<1>b', SymbolKind.PROOF_STEP, 'ASSUME Q PROVE P'),
        ('<2>a', SymbolKind.PROOF_STEP, 'P'),
        ('L', SymbolKind.THEOREM, 'THEOREM L == P'),
        ('P', SymbolKind.OPERATOR, 'P == TRUE'),
    )
    symbols = tuple(Symbol(name, name, kind, name, 'M', context_id=context.id, statement=statement)
                    for name, kind, statement in declarations)
    steps = tuple(ProofStep(name, name, name, int(name[1]), False, symbol_id=name)
                  for name in ('<1>a', '<1>b', '<2>a'))
    outlines = (ProofOutline('T', 'T', steps[:2]), ProofOutline('<1>b', '<1>b', steps[2:]))
    edges = (Edge('<2>a', 'L', EdgeKind.CITES), Edge('<2>a', 'P', EdgeKind.EXPANDS))
    batch = AnalysisBatch(context.id, snapshot.id, symbols, edges, input_digests=snapshot.source_digests,
                          completeness=Completeness.COMPLETE, proofs=outlines)
    store = SQLiteStore(config)
    store.replace_snapshot(snapshot, (batch,))
    queries = ProofQueries(store)
    page = queries.context(snapshot.id, 'M!<2>a')
    roles = {(item.role, item.symbol.id) for item in page.items}
    assert ('parent', '<1>b') in roles
    assert ('ancestor', 'T') in roles
    assert ('visible_hypothesis', '<1>a') in roles
    assert ('citation', 'L') in roles
    assert ('definition_expansion', 'P') in roles
    assert {(item.symbol.id, item.text) for item in page.items if item.role == 'theorem_hypothesis'} == {
        ('T', 'P'), ('<1>b', 'Q'),
    }
    assert all(item.provenance == 'conservative' for item in page.items if 'hypothesis' in item.role)
    assert any(d.code == 'obligation_hypotheses_unavailable' for d in page.diagnostics)
    first = queries.context(snapshot.id, '<2>a', limit=1)
    assert first.next_cursor
    second = queries.context(snapshot.id, '<2>a', limit=1, cursor=first.next_cursor)
    assert second.items != first.items
    assert not queries.context(snapshot.id, 'P').items


def test_formula_features_preserve_qualified_names_and_nested_comments():
    assert _features(r'\A x : M!x') != _features(r'\A y : M!y')
    assert _features(r'\A x : P(x)') == _features(r'\A y : P(y)')
    assert 'M!P' in _features('M!P(1)')
    assert _formula(r'THEOREM T == (* \* (* nested *) *) TRUE', declaration=True) == 'TRUE'
