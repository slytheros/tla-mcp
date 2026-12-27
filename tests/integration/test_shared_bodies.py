from dataclasses import replace
from pathlib import Path

from benchmarks.coverage import audit
from tla_mcp.adapters.bindings import imported_bodies
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import (
    AnalysisBatch,
    CoverageGap,
    Edge,
    EdgeKind,
    SourceSpan,
    Symbol,
    SymbolKind,
    WorkspaceConfig,
)
from tla_mcp.workspace import capture_workspace


def test_shared_occurrences_keep_context_order_and_history(tmp_path: Path):
    roots = tmp_path / "roots"
    roots.mkdir()
    for name in ("A", "B", "C"):
        (roots / f"{name}.tla").write_text(name)
    library = tmp_path / "lib"
    library.mkdir()
    (library / "Lib.tla").write_text("import")
    config = WorkspaceConfig(tmp_path, source_roots=(roots,), module_search_paths=(library,))
    store = SQLiteStore(config)

    def symbol(prefix, context_id, name, kind, span):
        return Symbol(name, prefix + name, kind, name, "Lib", span=span, context_id=context_id)

    def publish():
        contexts, snapshot = capture_workspace(config)
        batches = []
        for n, context in enumerate(contexts):
            prefix = snapshot.id + context.id
            site = SourceSpan("lib/Lib.tla", 1, 1, 1, 5)

            module = symbol(prefix, context.id, "Lib", SymbolKind.MODULE, site)
            owner = symbol(prefix, context.id, "Use", SymbolKind.OPERATOR, site)
            target = symbol(prefix, context.id, "x", SymbolKind.BOUND, replace(site, start_line=2, end_line=2))
            other = symbol(prefix, context.id, "y", SymbolKind.BOUND, replace(site, start_line=3, end_line=3))
            # The two contexts disagree on the order of target groups.
            targets = (target, other) if n == 0 else (other, target)
            edges = [Edge(module.id, owner.id, EdgeKind.CONTAINS)]
            for endpoint in targets:
                edges.extend(Edge(owner.id, endpoint.id, EdgeKind.REFERENCES, span=site,
                                  detail="reference", span_kind="token", application_span=site, occurrence=i)
                             for i in range(5))
            edges.append(Edge(owner.id, other.id, EdgeKind.CONTAINS))
            gaps = (CoverageGap("dropped_reference", owner.id),) if n == 2 else ()
            batches.append(AnalysisBatch(context.id, snapshot.id, (module, owner, target, other), tuple(edges),
                                         input_digests=snapshot.source_digests, graph_gaps=gaps))
        store.replace_snapshot(snapshot, tuple(batches))
        return snapshot, batches

    old, batches = publish()
    (roots / "A.tla").write_text("new root")
    new, newer = publish()
    with store._connect() as db:
        assert db.execute("SELECT count(*) FROM shared_bodies").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM body_occurrences").fetchone() == (10,)
        assert db.execute("SELECT count(*) FROM body_bindings").fetchone() == (8,)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    for snapshot, expected in ((old, batches), (new, newer)):
        with store.open_query(snapshot.id) as reader:
            for batch in expected:
                assert store.read_batch(snapshot.id, batch.context_id) == batch
                for symbol in batch.symbols:
                    for direction, attr in (("forward", "source_id"), ("reverse", "target_id")):
                        assert list(reader.adjacent(batch.context_id, symbol.id, direction)) == [
                            edge for edge in batch.edges if getattr(edge, attr) == symbol.id
                        ]
        assert sum(g["edges"] for g in audit(store, snapshot.id)["groups"]) == 30

    original = batches[0]
    body, = imported_bodies(original, "A.tla")
    assert body.eligible
    changed = replace(original, edges=tuple(
        replace(edge, target_id=original.symbols[3].id) if edge.target_id == original.symbols[2].id else edge
        for edge in original.edges
    ))
    different, = imported_bodies(changed, "A.tla")
    assert body.evidence[:2] == different.evidence[:2]
    assert body.evidence[2] != different.evidence[2]
