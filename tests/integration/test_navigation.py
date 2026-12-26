"""Navigation oracles using the persisted SANY graph."""
import hashlib
import os
import shutil
from pathlib import Path

import pytest

from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import EdgeKind, ExecutionLimits, SourceSpan, ToolchainConfig, WorkspaceConfig
from tla_mcp.index import SemanticIndex
from tla_mcp.queries import SemanticQueries
from tla_mcp.toolchain import discover_toolchain
from tla_mcp.workspace import discover


@pytest.fixture
def tools(sany_helper):
    tc, errors = discover_toolchain()
    if tc is None:
        if os.environ.get('TLA_MCP_REQUIRE_TOOLCHAIN') == '1':
            pytest.fail('; '.join(errors))
        pytest.skip('; '.join(errors))
    return ToolchainConfig(Path(shutil.which(tc.java) or tc.java).resolve(), tc.jar, sany_helper=sany_helper)


def index(root, tools, libraries=()):
    config = WorkspaceConfig(root, (Path('src'),), libraries, tools,
                             execution_limits=ExecutionLimits(enabled=True))
    store = SQLiteStore(config)
    snapshot = SemanticIndex(SanyAdapter(config), store).refresh(config)
    context, = discover(config)
    return SemanticQueries(store), snapshot.id, context.id


def test_semantic_fixture_navigation(tmp_path, tools):
    fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'semantics'
    (tmp_path / 'src').mkdir()
    shutil.copyfile(fixture / 'SemanticTest.tla', tmp_path / 'src/SemanticTest.tla')
    library = tmp_path / 'lib'
    library.mkdir()
    for module in ('A', 'B', 'Counter'):
        shutil.copyfile(fixture / f'{module}.tla', library / f'{module}.tla')
    queries, snapshot, context = index(tmp_path, tools, (library,))
    assert {s.qualified_name for s in queries.definition(snapshot, 'Same', context).items} >= {'A!Same', 'B!Same'}
    (root,) = queries.definition(snapshot, 'SemanticTest!RootThm', context).items
    result = queries.traverse(snapshot, root.id, 'forward', depth=1, limit=200)
    edges = {(i.edge.kind, i.target.qualified_name): i.edge for i in result.items}
    assert (EdgeKind.CITES, 'SemanticTest!MainThm') in edges
    assert edges[EdgeKind.EXPANDS, 'SemanticTest!BaseFact'].span == SourceSpan('src/SemanticTest.tla', 23, 49, 23, 57)
    (recursive,) = queries.definition(snapshot, 'SemanticTest!RecursiveSum', context).items
    assert any(i.source.id == recursive.id == i.target.id for i in queries.traverse(
        snapshot, recursive.id, 'forward', depth=1).items)


def test_slytheros_interaction_navigation(tmp_path, tools):
    suite_var = os.environ.get('TLA_MCP_INTERACTION')
    library_var = os.environ.get('TLA_MCP_TLAPS')
    if not suite_var or not library_var:
        if os.environ.get('TLA_MCP_REQUIRE_INTERACTION') == '1':
            pytest.fail('Set TLA_MCP_INTERACTION and TLA_MCP_TLAPS to the pinned R0 inputs')
        pytest.skip('Pinned SlytherOS interaction and TLAPS.tla paths not configured')
    suite, tlaps = Path(suite_var), Path(library_var)
    manifest = ''.join(f'{p.name} {hashlib.sha256(p.read_bytes()).hexdigest()}\n' for p in sorted(suite.glob('*.tla')))
    assert hashlib.sha256(manifest.encode()).hexdigest() == '9257fee4515ebaf0e556486094f57e6ed3ac7f131902269bd78de0b59945ee3b'
    assert hashlib.sha256(tlaps.read_bytes()).hexdigest() == '9afe54984062748a0568966434cc0945d682f8cd89fdbc38f73b5579751b0c55'
    (tmp_path / 'src').mkdir()
    shutil.copyfile(suite / 'ReceiveSafety.tla', tmp_path / 'src/ReceiveSafety.tla')
    library = tmp_path / 'interaction'
    library.mkdir()
    for path in suite.glob('*.tla'):
        if path.name != 'ReceiveSafety.tla':
            shutil.copyfile(path, library / path.name)
    shutil.copyfile(tlaps, library / 'TLAPS.tla')
    queries, snapshot, context = index(tmp_path, tools, (library,))
    (theorem,) = queries.definition(snapshot, 'ReceiveChronologyProof!PreserveChronology', context).items
    assert theorem.span == SourceSpan('interaction/ReceiveChronologyProof.tla', 7, 1, 10, 51)
    dependencies = queries.traverse(snapshot, theorem.id, 'forward', depth=1, limit=200)
    citations = {i.target.qualified_name: i.edge.span for i in dependencies.items if i.edge.kind == EdgeKind.CITES
                 and i.target.kind == 'theorem'}
    oracle = (
        ('AdvanceProof', 'AdvanceChronology', 8, 9), ('ProducerProof', 'PublishChronology', 8, 28),
        ('ProducerProof', 'MakeAvailableChronology', 8, 47), ('CaptureProof', 'CaptureChronology', 8, 72),
        ('CaptureProof', 'ReconcileChronology', 9, 4), ('OfferProof', 'OfferChronology', 9, 25),
        ('FrameProof', 'CancelChronology', 9, 42), ('FrameProof', 'ReuseChronology', 9, 60),
        ('FrameProof', 'NotifyChronology', 9, 77), ('Proof', 'StutterChronology', 10, 4),
    )
    assert citations == {
        f'ReceiveChronology{module}!{name}': SourceSpan(
            'interaction/ReceiveChronologyProof.tla', line, column, line, column + len(name),
        ) for module, name, line, column in oracle
    }
    assert {i.target.qualified_name for i in dependencies.items if i.edge.kind == EdgeKind.EXPANDS} == {
        'Receive!Next', 'Receive!SupplyEpisode',
    }
    impact = queries.impact(snapshot, theorem.id, depth=2, limit=200)
    assert any(i.source.qualified_name == 'ReceiveSafety!InvariantPreservation' and i.target.id == theorem.id
               and i.edge.kind == EdgeKind.CITES for i in impact.items)
    assert any(i.source.qualified_name == 'ReceiveSafety!Safety'
               and i.target.qualified_name == 'ReceiveSafety!InvariantPreservation'
               and i.edge.kind == EdgeKind.CITES for i in impact.items)
