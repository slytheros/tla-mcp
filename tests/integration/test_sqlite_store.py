import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread

import pytest

from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    Diagnostic,
    Edge,
    EdgeKind,
    ExecutionLimits,
    Symbol,
    SymbolKind,
    ToolchainConfig,
    WorkspaceConfig,
)
from tla_mcp.index import SemanticIndex
from tla_mcp.toolchain import discover_toolchain
from tla_mcp.workspace import capture, discover


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "A.tla").write_text("version 1")
    config = WorkspaceConfig(tmp_path)
    store = SQLiteStore(config)
    context, = discover(config)

    def generation():
        snapshot = capture(config, (context,))
        symbols = (
            Symbol("1", snapshot.id + "1", SymbolKind.OPERATOR, "Foo", "A",
                   context_id=context.id, statement="Foo == 42", comments="searchable commentary"),
            Symbol("2", snapshot.id + "2", SymbolKind.OPERATOR, "Bar", "A", context_id=context.id),
        )
        batch = AnalysisBatch(context.id, snapshot.id, symbols,
                              (Edge(symbols[0].id, symbols[1].id, EdgeKind.REFERENCES),),
                              (Diagnostic("coverage", "warning", "partial result"),),
                              snapshot.source_digests, Completeness.PARTIAL)
        return snapshot, (batch,)

    return config, store, generation


def test_roundtrip_and_indexes(setup):
    config, store, generation = setup
    snapshot, batches = generation()
    store.replace_snapshot(snapshot, batches)
    reopened = SQLiteStore(config)
    assert reopened.open_snapshot(snapshot.workspace_id).completeness == Completeness.PARTIAL
    assert reopened.read_batches(snapshot.id) == batches
    with sqlite3.connect(reopened.path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT name FROM symbol_fts WHERE symbol_fts MATCH 'Foo'").fetchall() == [("Foo",)]
        assert db.execute("SELECT name FROM symbol_fts WHERE symbol_fts MATCH 'commentary'").fetchall() == [("Foo",)]
        assert db.execute("SELECT COUNT(*) FROM edges WHERE target_id=?", (batches[0].symbols[1].id,)).fetchone() == (1,)


def test_bulk_adjacency_indexes_rollback_and_scope(setup):
    config, store, _ = setup
    (config.root / "B.tla").write_text("version 1")
    contexts = discover(config)
    snapshot = capture(config, contexts)
    batches = tuple(
        AnalysisBatch(
            context.id, snapshot.id,
            tuple(Symbol(uid, uid, SymbolKind.OPERATOR, uid, context.root_module, context_id=context.id)
                  for uid in ("source", "target")),
            (Edge("source", "target", EdgeKind.REFERENCES, detail=context.root_module),),
            (), snapshot.source_digests, Completeness.COMPLETE,
        )
        for context in contexts
    )

    def fail():
        raise RuntimeError("before head publication")

    with pytest.raises(RuntimeError, match="before head publication"):
        store.replace_snapshot(snapshot, batches, validate=fail)
    with pytest.raises(KeyError):
        store.open_snapshot(snapshot.workspace_id)
    with store._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM edges").fetchone() == (0,)
        for name, column in (("edges_source", "source_id"), ("edges_target", "target_id")):
            assert [row[2] for row in db.execute(f"PRAGMA index_info({name})")] == [column]

    store.replace_snapshot(snapshot, batches)
    with store.open_query(snapshot.id) as reader:
        for batch in batches:
            assert tuple(reader.adjacent(batch.context_id, "source", "forward")) == batch.edges
            assert tuple(reader.adjacent(batch.context_id, "target", "reverse")) == batch.edges


def test_failed_publication_rolls_back(setup):
    config, store, generation = setup
    first, batches = generation()
    store.replace_snapshot(first, batches)
    (config.root / "A.tla").write_text("version 2")
    second, batches = generation()

    def fail():
        raise RuntimeError("interruption")

    with pytest.raises(RuntimeError, match="interruption"):
        store.replace_snapshot(second, batches, validate=fail)
    assert store.open_snapshot(first.workspace_id).id == first.id
    with pytest.raises(KeyError):
        store.open_snapshot(first.workspace_id, second.id)


def test_concurrent_read_only_sees_published_generation(setup):
    config, store, generation = setup
    first, batches = generation()
    store.replace_snapshot(first, batches)
    (config.root / "A.tla").write_text("version 2")
    second, newer = generation()
    ready, resume = Event(), Event()
    errors = []

    def pause():
        ready.set()
        assert resume.wait(10)

    def publish():
        try:
            store.replace_snapshot(second, newer, validate=pause)
        except (AssertionError, sqlite3.Error, ValueError) as exc:
            errors.append(exc)

    writer = Thread(target=publish)
    writer.start()
    try:
        assert ready.wait(10)
        assert store.open_snapshot(first.workspace_id).id == first.id
        assert store.read_batches(first.id) == batches
    finally:
        resume.set()
        writer.join(10)
    assert not errors
    assert store.open_snapshot(first.workspace_id).id == second.id
    assert store.read_batches(second.id) == newer
    assert store.read_batches(first.id) == batches


def test_invalid_graph_preserves_head(setup):
    _, store, generation = setup
    snapshot, batches = generation()
    store.replace_snapshot(snapshot, batches)
    batch, = batches
    invalid = replace(batch, edges=(replace(batch.edges[0], target_id="missing"),))
    with pytest.raises(ValueError, match="edge"):
        store.replace_snapshot(snapshot, (invalid,))
    assert store.read_batches(snapshot.id) == batches


def test_schema_version_checked(setup):
    config, store, _ = setup
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE schema_version SET version=999")
    with pytest.raises(ValueError, match="schema"):
        SQLiteStore(config)


def test_process_interruption_preserves_head(setup):
    config, store, generation = setup
    first, batches = generation()
    store.replace_snapshot(first, batches)
    (config.root / "A.tla").write_text("version 2")
    second, _ = generation()
    script = """
import os
import sys
from pathlib import Path
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import AnalysisBatch, WorkspaceConfig
from tla_mcp.workspace import capture, discover
config = WorkspaceConfig(Path(sys.argv[1]))
store = SQLiteStore(config)
contexts = discover(config)
snapshot = capture(config, contexts)
batches = tuple(AnalysisBatch(c.id, snapshot.id) for c in contexts)
store.replace_snapshot(snapshot, batches, validate=lambda: os._exit(47))
"""
    result = subprocess.run([sys.executable, "-c", script, str(config.root)], check=False)
    assert result.returncode == 47
    reopened = SQLiteStore(config)
    assert reopened.open_snapshot(first.workspace_id).id == first.id
    assert reopened.read_batches(first.id) == batches
    with pytest.raises(KeyError):
        reopened.open_snapshot(first.workspace_id, second.id)


def test_sany_reused_batch_matches_fresh_extraction(tmp_path):
    toolchain, errors = discover_toolchain()
    if not toolchain:
        if os.environ.get("TLA_MCP_REQUIRE_TOOLCHAIN") == "1":
            pytest.fail("; ".join(errors))
        pytest.skip("; ".join(errors))
    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "semantics"
    src = tmp_path / "src"
    lib = tmp_path / "lib"
    unrelated = tmp_path / "unrelated"
    for directory in (src, lib, unrelated):
        directory.mkdir()
    for name in ("A", "B", "Counter"):
        shutil.copyfile(fixture_dir / f"{name}.tla", lib / f"{name}.tla")
    shutil.copyfile(fixture_dir / "SemanticTest.tla", src / "SemanticTest.tla")
    with (src / "SemanticTest.tla").open("a") as stream:
        stream.write("\\* oracle commentary\n")
    leaf = unrelated / "Leaf.tla"
    leaf.write_text("---- MODULE Leaf ----\nValue == 1\n====\n")
    config = WorkspaceConfig(
        tmp_path, (src, unrelated), (lib,),
        ToolchainConfig(Path(shutil.which(toolchain.java) or toolchain.java).resolve(), toolchain.jar),
        execution_limits=ExecutionLimits(enabled=True),
    )
    adapter = SanyAdapter(config)
    store = SQLiteStore(config)

    class CountingAnalyzer:
        def __init__(self):
            self.calls = []

        def analyse(self, context, snapshot):
            self.calls.append(context.root_module)
            return adapter.analyse(context, snapshot)

    counting = CountingAnalyzer()
    index = SemanticIndex(counting, store)
    first = index.refresh(config)
    context = next(c for c in discover(config) if c.root_module == "src/SemanticTest.tla")
    original = next(b for b in store.read_batches(first.id) if b.context_id == context.id)
    assert original.instances and original.proofs
    assert any("oracle commentary" in (s.comments or "") for s in original.symbols)
    counting.calls.clear()
    leaf.write_text("---- MODULE Leaf ----\nValue == 2\n====\n")
    second = index.refresh(config)
    assert counting.calls == ["unrelated/Leaf.tla"]
    cached = next(b for b in store.read_batches(second.id) if b.context_id == context.id)
    fresh = adapter.analyse(context, second)
    assert cached == fresh
    assert {s.id for s in cached.symbols}.isdisjoint({s.id for s in original.symbols})

    counting.calls.clear()
    (lib / "B.tla").write_text("---- MODULE B ----\nEXTENDS Naturals\nSame(x) == x * 3\n====\n")
    third = index.refresh(config)
    assert counting.calls == ["src/SemanticTest.tla"]
    imported = next(b for b in store.read_batches(third.id) if b.context_id == context.id)
    assert imported == adapter.analyse(context, third)
    assert dict(imported.input_digests)["lib/B.tla"] != dict(cached.input_digests)["lib/B.tla"]

    (lib / "B.tla").unlink()
    fourth = index.refresh(config)
    invalid = next(b for b in store.read_batches(fourth.id) if b.context_id == context.id)
    assert invalid.completeness == Completeness.PARTIAL
    assert not invalid.edges
    assert invalid.diagnostics
    assert store.read_generation(third.workspace_id, third.id)[1] == store.read_batches(third.id)


def test_same_snapshot_retry_improves_coverage_without_downgrade(setup):
    _, store, generation = setup
    snapshot, batches = generation()
    batch, = batches
    unavailable = AnalysisBatch(batch.context_id, snapshot.id)
    store.replace_snapshot(snapshot, (unavailable,))
    assert store.read_generation(snapshot.workspace_id)[0].completeness == Completeness.UNAVAILABLE
    store.replace_snapshot(snapshot, batches)
    store.replace_snapshot(snapshot, (unavailable,))
    published, graph = store.read_generation(snapshot.workspace_id)
    assert published.completeness == Completeness.PARTIAL
    assert graph == batches


def test_direct_store_rejects_stale_snapshot(setup):
    config, store, generation = setup
    first, batches = generation()
    store.replace_snapshot(first, batches)
    (config.root / "A.tla").write_text("version 2")
    second, newer = generation()
    (config.root / "A.tla").write_text("version 3")
    with pytest.raises(ValueError, match="changed"):
        store.replace_snapshot(second, newer)
    assert store.open_snapshot(first.workspace_id).id == first.id


def test_publication_stages_without_publishing(setup):
    config, store, generation = setup
    snapshot, batches = generation()
    context, = discover(config)
    with store.open_publication(snapshot, (context,)) as publication:
        publication.stage(context, batches[0])
        with pytest.raises(KeyError):
            store.open_snapshot(snapshot.workspace_id, snapshot.id)
    with pytest.raises(KeyError):
        store.open_snapshot(snapshot.workspace_id, snapshot.id)
    assert not list(store.state_dir.glob("stage-*"))


def test_publication_publishes_one_atomic_generation(setup):
    config, store, generation = setup
    snapshot, batches = generation()
    context, = discover(config)
    with store.open_publication(snapshot, (context,)) as publication:
        publication.stage(context, batches[0])
        publication.publish()
    published, graph = store.read_generation(snapshot.workspace_id)
    assert published.id == snapshot.id
    assert published.completeness == Completeness.PARTIAL
    assert graph == batches
    assert store.open_snapshot(snapshot.workspace_id).id == snapshot.id


def test_publication_retry_replaces_rows_without_duplicate_keys(setup):
    config, store, generation = setup
    snapshot, batches = generation()
    context, = discover(config)
    unavailable = AnalysisBatch(context.id, snapshot.id)

    with store.open_publication(snapshot, (context,)) as first:
        first.stage(context, unavailable)
        first.publish()
    assert store.read_generation(snapshot.workspace_id)[0].completeness == Completeness.UNAVAILABLE

    # Retrying the same snapshot id must overwrite the rows the first generation left behind.
    with store.open_publication(snapshot, (context,)) as retry:
        retry.stage(context, batches[0])
        retry.publish()
    published, graph = store.read_generation(snapshot.workspace_id)
    assert published.completeness == Completeness.PARTIAL
    assert graph == batches
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM symbol_fts").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM contexts").fetchone() == (1,)

    # A worse retry keeps the better graph and still touches no primary key twice.
    with store.open_publication(snapshot, (context,)) as worse:
        worse.stage(context, unavailable)
        worse.publish()
    assert store.read_generation(snapshot.workspace_id) == (published, batches)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM symbol_fts").fetchone() == (2,)


def test_publication_rejects_incomplete_inventory(setup):
    config, store, generation = setup
    snapshot, _batches = generation()
    context, = discover(config)
    publication = store.open_publication(snapshot, (context,))
    try:
        with pytest.raises(ValueError, match="Missing or unexpected"):
            publication.publish()
    finally:
        publication.close()
    assert not list(store.state_dir.glob("stage-*"))


def test_publication_rejects_foreign_and_duplicate_batches(setup):
    config, store, generation = setup
    snapshot, batches = generation()
    context, = discover(config)
    with store.open_publication(snapshot, (context,)) as publication:
        with pytest.raises(ValueError, match="different context or snapshot"):
            publication.stage(context, replace(batches[0], snapshot_id="elsewhere"))
        with pytest.raises(ValueError, match="root module"):
            publication.stage(context, replace(batches[0], input_digests=()))
        publication.stage(context, batches[0])
        with pytest.raises(ValueError, match="Duplicate context batches"):
            publication.stage(context, batches[0])


def test_publication_interruption_preserves_head(setup):
    config, store, generation = setup
    first, batches = generation()
    store.replace_snapshot(first, batches)
    (config.root / "A.tla").write_text("version 2")
    second, _ = generation()
    script = """
import os
import sys
from pathlib import Path
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import AnalysisBatch, WorkspaceConfig
from tla_mcp.workspace import capture, discover
config = WorkspaceConfig(Path(sys.argv[1]))
store = SQLiteStore(config)
contexts = discover(config)
snapshot = capture(config, contexts)
batches = tuple(AnalysisBatch(c.id, snapshot.id) for c in contexts)
with store.open_publication(snapshot, contexts) as publication:
    for context, batch in zip(contexts, batches):
        publication.stage(context, batch)
    publication.publish(validate=lambda: os._exit(47))
"""
    result = subprocess.run([sys.executable, "-c", script, str(config.root)], check=False)
    assert result.returncode == 47
    reopened = SQLiteStore(config)
    assert reopened.open_snapshot(first.workspace_id).id == first.id
    assert reopened.read_batches(first.id) == batches
    with pytest.raises(KeyError):
        reopened.open_snapshot(first.workspace_id, second.id)


def test_complete_graph_cannot_omit_its_root_input(setup):
    _, store, generation = setup
    snapshot, batches = generation()
    batch, = batches
    with pytest.raises(ValueError, match="root module"):
        store.replace_snapshot(snapshot, (replace(batch, input_digests=()),))
    with pytest.raises(KeyError):
        store.open_snapshot(snapshot.workspace_id)


def test_large_batch_persistence_uses_individual_rows(setup):
    _config, store, generation = setup
    snapshot, batches = generation()
    original = batches[0]
    batch = replace(original, edges=original.edges * 500)
    store.replace_snapshot(snapshot, (batch,))
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT length(batch) FROM contexts").fetchone()[0] < 2048
    assert store.read_batches(snapshot.id) == (batch,)
    assert store.read_batch(snapshot.id, batch.context_id) == batch


def test_legacy_batch_payload_still_reads(setup):
    import json
    from dataclasses import asdict

    _config, store, generation = setup
    snapshot, batches = generation()
    store.replace_snapshot(snapshot, batches)
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE contexts SET batch=?", (json.dumps(asdict(batches[0])),))
    assert store.read_batches(snapshot.id) == batches
    assert store.read_batch(snapshot.id, batches[0].context_id) == batches[0]
