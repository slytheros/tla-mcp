"""Task 2 oracle tests through the workspace semantic adapter."""

from __future__ import annotations

import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from tla_mcp import index
from tla_mcp.adapters import sany, sqlite_store
from tla_mcp.config import validate_config
from tla_mcp.domain import ExecutionLimits, SourceSpan, ToolchainConfig, WorkspaceConfig
from tla_mcp.toolchain import RunOutcome, Status, discover_toolchain
from tla_mcp.workspace import capture, capture_workspace, discover

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "semantics"


@pytest.fixture(scope="module")
def tools():
    toolchain, errors = discover_toolchain()
    if not toolchain:
        if os.environ.get("TLA_MCP_REQUIRE_TOOLCHAIN") == "1":
            pytest.fail("; ".join(errors))
        pytest.skip("; ".join(errors))
    return ToolchainConfig(Path(shutil.which(toolchain.java) or toolchain.java).resolve(), toolchain.jar)


@pytest.fixture
def config(tmp_path, tools, sany_helper):
    tools = replace(tools, sany_helper=sany_helper)
    root = tmp_path / "project"
    shutil.copytree(FIXTURES, root)
    return WorkspaceConfig(root, toolchain=tools, execution_limits=ExecutionLimits(enabled=True))


def analyse(config, name):
    contexts = discover(config)
    snapshot = capture(config, contexts)
    context = next(c for c in contexts if c.root_module == name)
    return sany.SanyAdapter(config).analyse(context, snapshot)


def symbol(batch, name):
    matches = [s for s in batch.symbols if s.qualified_name == name]
    assert len(matches) == 1, matches
    return matches[0]


def test_bindings_follow_actual_scope_and_spans(config):
    batch = analyse(config, "SemanticTest.tla")
    assert batch.completeness != "unavailable", batch.diagnostics
    main = symbol(batch, "SemanticTest!MainOp")
    for name, column in [("IA!Same", 11), ("IB!Same", 24), ("C1!Count", 37), ("C2!Count", 48)]:
        target = symbol(batch, f"SemanticTest!{name}")
        assert any(e.source_id == main.id and e.target_id == target.id and e.kind == "references"
                   and e.span.path == "SemanticTest.tla" and e.span.start_column == column
                   for e in batch.edges if e.span)
    shadow = symbol(batch, "SemanticTest!ShadowTest")
    for use, declaration in [(34, 23), (59, 48)]:
        (edge,) = {e for e in batch.edges if e.source_id == shadow.id and e.kind == "references"
                   and e.span and e.span.start_line == 14 and e.span.start_column == use
                   and e.span.end_column == use + 1}
        target = next(s for s in batch.symbols if s.id == edge.target_id)
        assert target.name == "x" and target.span.start_column == declaration
    local = symbol(batch, "SemanticTest!LocalHelper")
    assert local.visibility == "local"
    assert symbol(batch, "SemanticTest!InnerOp").visibility == "lexical"
    assert any(e.source_id == symbol(batch, "SemanticTest!LocalUser").id and e.target_id == local.id
               and e.kind == "references" for e in batch.edges)
    assert len({s.id for s in batch.symbols}) == len(batch.symbols)
    ids = {s.id for s in batch.symbols}
    assert all(e.source_id in ids and e.target_id in ids for e in batch.edges)


def test_named_instances_and_default_substitutions(config):
    batch = analyse(config, "DefaultInstance.tla")
    assert batch.completeness != "unavailable", batch.diagnostics
    instances = {i.name: i for i in batch.instances}
    implicit, explicit = instances["Implicit"], instances["Explicit"]
    assert implicit.iid != explicit.iid
    formal = symbol(batch, "Counter!MaxValue")
    value = symbol(batch, "DefaultInstance!MaxValue")
    for inst in (implicit, explicit):
        (subst,) = inst.substitutions
        assert subst.formal_sid == formal.id
        assert any(r.target_sid == value.id for r in subst.value_refs)
    assert implicit.substitutions[0].value_literals == ()
    assert implicit.substitutions[0].defaulted is True
    assert implicit.substitutions[0].expression == "MaxValue"
    assert explicit.substitutions[0].defaulted is False
    assert explicit.substitutions[0].expression == "MaxValue + 1"
    assert explicit.substitutions[0].value_literals == ("1",)
    a = symbol(batch, "DefaultInstance!Implicit!Count")
    b = symbol(batch, "DefaultInstance!Explicit!Count")
    assert a.id != b.id and a.instance_id == implicit.iid and b.instance_id == explicit.iid
    assert a.span.path == b.span.path == "DefaultInstance.tla"
    if config.toolchain.sany_helper:
        assert a.origin_id == b.origin_id == symbol(batch, "Counter!Count").id
        assert batch.coverage_details.instances == "complete"
    assert not any(e.source_id == a.id and e.target_id == value.id and e.kind == "references" for e in batch.edges)
    assert any(e.source_id == implicit.iid and e.target_id == value.id and e.span_kind == "generated"
               for e in batch.edges)
    assert batch.input_digests
    assert a.id == symbol(analyse(config, "DefaultInstance.tla"), a.qualified_name).id


def test_proof_and_import_edges(config):
    batch = analyse(config, "SemanticTest.tla")
    root = symbol(batch, "SemanticTest!RootThm")
    theorem = symbol(batch, "SemanticTest!MainThm")
    base = symbol(batch, "SemanticTest!BaseFact")
    assert any(e.source_id == root.id and e.target_id == theorem.id and e.kind == "cites" for e in batch.edges)
    (expansion,) = [e for e in batch.edges if e.source_id == root.id and e.target_id == base.id and e.kind == "expands"]
    assert expansion.span == SourceSpan("SemanticTest.tla", 23, 49, 23, 57)
    assert expansion.span_kind == "token"
    outline = next(p for p in batch.proofs if p.theorem_sid == root.id)
    assert outline.root_by_only
    assert outline.root_by_facts[0].target_id == theorem.id
    assert outline.root_by_defs[0].target_id == base.id
    assert outline.root_by_defs[0].span == expansion.span
    main_outline = next(p for p in batch.proofs if p.theorem_sid == theorem.id)
    assert [step.name for step in main_outline.steps] == ["<1>1", "<1>2", "<1>3"]
    assert main_outline.steps[-1].is_qed
    assert main_outline.steps[1].facts[0].target_id == main_outline.steps[0].symbol_id
    module = symbol(batch, "SemanticTest")
    natural = symbol(batch, "Naturals")
    for member in (root, theorem, symbol(batch, "SemanticTest!A1")):
        assert member.visibility == "module"
        assert any(e.source_id == module.id and e.target_id == member.id and e.kind == "contains"
                   for e in batch.edges)
    assert module.span == SourceSpan("SemanticTest.tla", 1, 13, 1, 25)
    assert any(e.source_id == module.id and e.target_id == natural.id and e.kind == "extends_module"
               and e.provenance == "resolved" for e in batch.edges)


@pytest.mark.parametrize("name, message", [
    ("InvalidLocal.tla", "LocalHelper"),
    ("InvalidShadow.tla", "Multiply-defined"),
    ("InvalidModule.tla", "InvalidModule"),
])
def test_invalid_sources_are_partial(config, name, message):
    batch = analyse(config, name)
    assert batch.completeness == "partial"
    assert any(message in d.message for d in batch.diagnostics)
    assert name in dict(batch.input_digests)


@pytest.mark.parametrize("xml", [
    "<something/>",
    "<!DOCTYPE modules [<!ENTITY x 'bad'>]><modules>&x;</modules>",
    ("<modules><RootModule>SemanticTest</RootModule><context>"
     "<entry><UID>1</UID><ModuleNode><uniquename>SemanticTest</uniquename></ModuleNode></entry>"
     "<entry><UserDefinedOpKind><uniquename>Oops</uniquename></UserDefinedOpKind></entry>"
     "</context></modules>"),
    ("<modules><RootModule>SemanticTest</RootModule><context>"
     "<entry><UID>1</UID><ModuleNode><uniquename>SemanticTest</uniquename></ModuleNode></entry>"
     "<entry><UID>2</UID><UnknownKind/></entry></context></modules>"),
])
def test_unrecognized_frontend_output(config, monkeypatch, xml):
    config = replace(config, toolchain=replace(config.toolchain, sany_helper=None))

    def invalid(*args, **kwargs):
        if "stdout_path" in kwargs:
            kwargs["stdout_path"].write_text(xml)
        return RunOutcome(Status.OK, 0, 0)
    monkeypatch.setattr(sany, "run_process", invalid)
    batch = analyse(config, "SemanticTest.tla")
    assert batch.completeness == "unavailable"
    assert batch.diagnostics
    assert not batch.symbols


def test_contexts_isolate_same_named_modules_and_libraries(config):
    root = config.root
    for name, value in [("one", "1"), ("two", "2")]:
        directory = root / name
        directory.mkdir()
        (directory / "Same.tla").write_text(f"---- MODULE Same ----\nValue == {value}\n====\n")
        (directory / "Consumer.tla").write_text("---- MODULE Consumer ----\nEXTENDS Same\nUse == Value\n====\n")
    config = replace(config, source_roots=(Path("one"), Path("two")))
    one = analyse(config, "one/Consumer.tla")
    two = analyse(config, "two/Consumer.tla")
    a, b = symbol(one, "Same!Value"), symbol(two, "Same!Value")
    assert a.id != b.id
    assert a.span.path == "one/Same.tla"
    assert b.span.path == "two/Same.tla"
    assert ("one/Same.tla" in dict(one.input_digests) and "two/Same.tla" not in dict(one.input_digests))


def test_snapshot_mismatch_and_disabled_frontend(config, monkeypatch):
    contexts = discover(config)
    snapshot = capture(config, contexts)
    context = next(c for c in contexts if c.root_module == "SemanticTest.tla")
    monkeypatch.setattr(sany, "run_process", lambda *a, **kw: pytest.fail("Tool must not be invoked"))
    disabled = replace(config, execution_limits=ExecutionLimits(enabled=False))
    assert sany.SanyAdapter(disabled).analyse(context, snapshot).completeness == "unavailable"
    (config.root / "A.tla").write_text("---- MODULE A ----\nChanged == TRUE\n====\n")
    batch = sany.SanyAdapter(config).analyse(context, snapshot)
    assert batch.completeness == "unavailable"
    assert any(d.code == "snapshot_mismatch" for d in batch.diagnostics)


@pytest.mark.parametrize("processes", [False, True])
def test_parallel_index_uses_only_boundary_workspace_captures(tmp_path, tools, monkeypatch, processes):
    (tmp_path / "A.tla").write_text("---- MODULE A ----\nValue == TRUE\n====\n")
    (tmp_path / "B.tla").write_text("---- MODULE B ----\nEXTENDS A\nUse == Value\n====\n")
    config = WorkspaceConfig(tmp_path, toolchain=tools, execution_limits=ExecutionLimits(enabled=True, max_workers=2))
    adapter = sany.SanyAdapter(config)
    contexts, snapshot = capture_workspace(config)
    expected = tuple(sorted((adapter.analyse(c, snapshot) for c in contexts), key=lambda b: b.context_id))
    captures = []

    def counted(workspace):
        captures.append(workspace)
        return capture_workspace(workspace)

    monkeypatch.setattr(index, "capture_workspace", counted)
    monkeypatch.setattr(sqlite_store, "capture_workspace", counted)
    monkeypatch.setattr(sany, "capture_workspace", lambda *_: pytest.fail("Unexpected per-module recapture"))
    store = sqlite_store.SQLiteStore(config)
    published = index.SemanticIndex(adapter, store, processes=processes).refresh(config)
    assert len(captures) == 2
    assert published == snapshot
    assert store.read_batches(published.id) == expected
    assert all(batch.symbols for batch in expected)


@pytest.mark.parametrize("delete", [False, True])
def test_prepared_analysis_rejects_changed_captured_candidates(config, monkeypatch, delete):
    config = validate_config(config)
    contexts, snapshot = capture_workspace(config)
    analyse_captured = sany.SanyAdapter(config).prepare(config, contexts, snapshot)
    source = config.root / "A.tla"
    if delete:
        source.unlink()
    else:
        source.write_text("---- MODULE A ----\nChanged == TRUE\n====\n")
    monkeypatch.setattr(sany, "run_process", lambda *_args, **_kwargs: pytest.fail("Tool must not be invoked"))
    context = next(c for c in contexts if c.root_module == "SemanticTest.tla")
    batch = analyse_captured(context)
    assert any(d.code == "snapshot_mismatch" for d in batch.diagnostics)


def test_external_libraries_follow_declared_order(config, tmp_path):
    for name, value in (("first", "1"), ("second", "2")):
        path = tmp_path / name
        path.mkdir()
        (path / "Shared.tla").write_text(f"---- MODULE Shared ----\nValue == {value}\n====\n")
    (config.root / "Consumer.tla").write_text("---- MODULE Consumer ----\nEXTENDS Shared\nUse == Value\n====\n")
    config = replace(config, module_search_paths=(tmp_path / "first", tmp_path / "second"))
    first = analyse(config, "Consumer.tla")
    reversed_config = replace(config, module_search_paths=tuple(reversed(config.module_search_paths)))
    second = analyse(reversed_config, "Consumer.tla")
    a, b = symbol(first, "Shared!Value"), symbol(second, "Shared!Value")
    assert a.span.path == b.span.path == "library://0/Shared.tla"
    assert a.statement == "Value == 1"
    assert b.statement == "Value == 2"
    assert a.id != b.id


def test_capped_reference_coverage(config):
    contexts = discover(config)
    snapshot = capture(config, contexts)
    context = next(c for c in contexts if c.root_module == "SemanticTest.tla")
    batch = sany.SanyAdapter(config, max_body_references=0).analyse(context, snapshot)
    assert batch.completeness == "partial"
    assert any(d.code == "body_references_dropped" for d in batch.diagnostics)
    assert batch.coverage_details.bindings == "partial"


def test_nested_instance_coverage_is_explicit(config):
    (config.root / "NestedInstance.tla").write_text(
        "---- MODULE NestedInstance ----\n"
        "CONSTANT MaxValue\n"
        "Use == LET LocalInstance == INSTANCE Counter IN LocalInstance!Count\n"
        "====\n"
    )
    batch = analyse(config, "NestedInstance.tla")
    assert batch.completeness == "partial"
    assert symbol(batch, "NestedInstance!LocalInstance!Count").instance_id is None
    assert any("full instance context" in d.message for d in batch.diagnostics)
    assert batch.coverage_details.instances == "partial"


def test_simple_explicit_bindings_complete(config):
    (config.root / "Simple.tla").write_text("---- MODULE Simple ----\nFoo == TRUE\nBar == Foo\n====\n")
    batch = analyse(config, "Simple.tla")
    assert batch.completeness == "complete"
    foo, bar = symbol(batch, "Simple!Foo"), symbol(batch, "Simple!Bar")
    assert any(e.source_id == bar.id and e.target_id == foo.id and e.span_kind == "token"
               and e.span == SourceSpan("Simple.tla", 3, 8, 3, 11) for e in batch.edges)


@pytest.mark.parametrize("sany_helper", ["java"], indirect=True)
def test_unnamed_theorem_and_qed_keep_their_own_citations(config):
    (config.root / "Unnamed.tla").write_text(
        "---- MODULE Unnamed ----\n"
        "Base == TRUE\n"
        "THEOREM Claim == Base\n"
        "<1>1. Base BY DEF Base\n"
        "<1> QED BY <1>1\n"
        "THEOREM Base BY Claim\n"
        "====\n"
    )
    batch = analyse(config, "Unnamed.tla")
    claim = symbol(batch, "Unnamed!Claim")
    outline = next(p for p in batch.proofs if p.theorem_sid == claim.id)
    first, qed = outline.steps
    assert qed.is_qed and qed.symbol_id
    assert qed.facts[0].target_id == first.symbol_id
    assert any(e.source_id == qed.symbol_id and e.target_id == first.symbol_id and e.kind == "cites"
               for e in batch.edges)
    anonymous = next(s for s in batch.symbols if s.kind == "theorem" and s.span.start_line == 6)
    assert any(e.source_id == anonymous.id and e.target_id == claim.id and e.kind == "cites"
               for e in batch.edges)
    assert not any(d.code == "unresolved_reference" for d in batch.diagnostics)


def test_repeated_def_uses_keep_both_locations(config):
    (config.root / "Repeated.tla").write_text(
        "---- MODULE Repeated ----\n"
        "X == TRUE\n"
        "THEOREM Claim == X BY ONLY TRUE DEF X, (* X, ignored *)\n"
        "\tX\n"
        "====\n"
    )
    batch = analyse(config, "Repeated.tla")
    claim = symbol(batch, "Repeated!Claim")
    spans = [SourceSpan("Repeated.tla", 3, 37, 3, 38), SourceSpan("Repeated.tla", 4, 9, 4, 10)]
    edges = [edge for edge in batch.edges if edge.source_id == claim.id and edge.kind == "expands"]
    assert [edge.span for edge in edges] == spans
    assert [edge.occurrence for edge in edges] == [0, 1]
    assert all(edge.target_id == symbol(batch, "Repeated!X").id for edge in edges)
    proof, = batch.proofs
    assert [ref.span for ref in proof.root_by_defs] == spans
    assert batch.coverage_details.missing_edges == 0


@pytest.mark.parametrize("sany_helper", ["java"], indirect=True)
def test_operator_child_locations_and_instance_members(config):
    (config.root / "Shape.tla").write_text(
        "---- MODULE Shape ----\n"
        "EXTENDS Naturals\n"
        "A(v) == INSTANCE Counter WITH MaxValue <- v\n"
        "VARIABLE x\n"
        "Check(y) == (x' = y) /\\ ~(y = 1) /\\ (x = 2)\n"
        "Access == <<x, x>>[1] = [a |-> x].a\n"
        "Test == A(2)!Count\n"
        "Call == A(2)!Increment(3)\n"
        "====\n"
    )
    batch = analyse(config, "Shape.tla")
    assert batch.completeness != "unavailable", batch.diagnostics
    source = (config.root / "Shape.tla").read_text().splitlines()
    names = {s.id: s.name for s in batch.symbols}
    sites = {}
    for edge in batch.edges:
        if not edge.span or edge.span.path != "Shape.tla" or not edge.application_span:
            continue
        assert edge.span_kind == "token"
        span = edge.span
        sites[span.start_line, span.start_column] = (names[edge.target_id],
                                                     source[span.start_line - 1][span.start_column - 1:span.end_column - 1])
    assert sites[5, 15] == ("'", "'")
    assert sites[5, 17] == ("=", "=")
    assert sites[5, 22] == (r"\land", "/\\")
    assert sites[5, 25] == (r"\lnot", "~")
    assert sites[5, 29] == ("=", "=")
    assert sites[6, 19] == ("$FcnApply", "[")
    assert sites[6, 34] == ("$RcdSelect", ".")
    assert sites[7, 14] == ("A!Count", "Count")
    assert sites[8, 14] == ("A!Increment", "Increment")


@pytest.mark.parametrize("sany_helper", ["java"], indirect=True)
def test_proof_selector_and_separate_directive_sites(config):
    (config.root / "Selector.tla").write_text(
        "---- MODULE Selector ----\n"
        "X == TRUE\n"
        "THEOREM Claim == TRUE\n"
        "<1> USE DEF X\n"
        "<1> HIDE DEF X\n"
        "<1>5. \\A value : value = value BY TRUE\n"
        "<1>7. TRUE BY ONLY <1>5!(TRUE),TRUE\n"
        "<1> QED BY <1>7 DEF X\n"
        "====\n"
    )
    batch = analyse(config, "Selector.tla")
    proof, = batch.proofs
    assert [ref.span.start_line for ref in proof.directives] == [4, 5]
    assert not proof.root_by_defs
    assert proof.steps[-1].defs[0].span.start_line == 8
    target = symbol(batch, "Selector!<1>5")
    owner = symbol(batch, "Selector!<1>7")
    edge, = [edge for edge in batch.edges if edge.source_id == owner.id and edge.target_id == target.id]
    assert edge.kind == "cites" and edge.span_kind == "token"
    assert edge.span == SourceSpan("Selector.tla", 7, 20, 7, 24)
    assert edge.application_span == SourceSpan("Selector.tla", 7, 20, 7, 31)


@pytest.mark.parametrize("sany_helper", ["java"], indirect=True)
def test_instance_selectors_and_projected_bindings(config):
    from tla_mcp.queries import SemanticQueries

    (config.root / "Origin.tla").write_text(
        "---- MODULE Origin ----\n"
        "CONSTANT C\n"
        "Read == C\n"
        "THEOREM Witness == \\A x : x = x BY TRUE\n"
        "====\n"
    )
    (config.root / "Middle.tla").write_text(
        "---- MODULE Middle ----\n"
        "CONSTANT C\n"
        "Inner == INSTANCE Origin\n"
        "====\n"
    )
    (config.root / "Copies.tla").write_text(
        "---- MODULE Copies ----\n"
        "CONSTANT A, B\n"
        "First == INSTANCE Origin WITH C <- A\n"
        "Second == INSTANCE Origin WITH C <- B\n"
        "Outer == INSTANCE Middle WITH C <- A\n"
        "THEOREM Result == TRUE\n"
        "<1>1. First!Witness!(A) BY TRUE\n"
        "<1>2. Second!Witness!(B) BY TRUE\n"
        "<1> QED BY TRUE\n"
        "====\n"
    )
    batch = analyse(config, "Copies.tla")
    assert batch.graph_gaps is not None
    nested = symbol(batch, "Copies!Outer!Inner!Read")
    assert nested.origin_id == symbol(batch, "Origin!Read").id
    sites = {i.iid: i.name for i in batch.instances}
    assert [sites[i] for i in nested.instance_path] == ["Outer", "Inner"]
    contexts, snapshot = capture_workspace(config)
    context = next(c for c in contexts if c.root_module == "Copies.tla")
    store = sqlite_store.SQLiteStore(config)
    store.replace_snapshot(snapshot, tuple(analyse(config, c.root_module) for c in contexts))
    queries = SemanticQueries(store)
    for name, value, line in [("First", "A", 7), ("Second", "B", 8)]:
        witness = symbol(batch, f"Copies!{name}!Witness")
        edge, = [e for e in batch.edges if e.target_id == witness.id and e.kind == "references"]
        assert edge.span_kind == "token" and edge.span.start_line == line
        assert edge.application_span.start_column < edge.span.start_column
        page = queries.navigate(snapshot.id, f"Copies!{name}!Read", "dependencies", context.id,
                                depth=1, edge_kind="references")
        assert [item.target.name for item in page.items] == [value]
        assert page.items[0].edge.detail == "instance_projection"
        assert page.query_coverage.status == "partial"
    page = queries.navigate(snapshot.id, "Copies!Result", "dependencies", context.id, depth=1, edge_kind="cites")
    assert page.query_coverage.status == "complete" and not page.items


def test_review_105_incremental_refresh(config):
    from tla_mcp.main import WorkspaceService

    root = config.root
    config = replace(config, source_roots=(Path("review"),))
    review = root / "review"
    review.mkdir()
    proof = review / "Proof.tla"
    caller = review / "Caller.tla"
    other = review / "Other.tla"
    proof.write_text("---- MODULE Proof ----\nTHEOREM OldClaim == TRUE\n====\n")
    caller.write_text("---- MODULE Caller ----\nTHEOREM Check == TRUE\n====\n")
    other.write_text("---- MODULE Other ----\nTHEOREM OtherClaim == TRUE\n====\n")
    service = WorkspaceService(config)
    first = service.refresh_index()
    contexts = {item["root_module"]: item["context_id"] for item in first.items}
    proof.write_text("---- MODULE Proof ----\nTHEOREM NewClaim == TRUE\n====\n")
    caller.write_text("---- MODULE Caller ----\nEXTENDS Proof\nTHEOREM Check == NewClaim\n====\n")

    missing = service.search_symbols("NewClaim", concise=True)
    assert not missing.items and missing.query_coverage.status == "unknown"
    assert {m["path"] for m in missing.module_freshness if m["status"] == "stale"} == {
        "review/Proof.tla", "review/Caller.tla"
    }
    old, = service.search_symbols("OldClaim").items
    assert old["stale"] and old["snapshot_id"] == first.snapshot_id
    independent = service.search_symbols("OtherClaim", context_id=contexts["review/Other.tla"])
    assert not independent.items[0]["stale"]
    assert not independent.stale
    absent = service.search_symbols("DefinitelyMissing", context_id=contexts["review/Other.tla"])
    assert absent.absence == ("absent" if config.toolchain.sany_helper else "unknown")
    other.write_text("---- MODULE Other ----\nTHEOREM Revised == TRUE\n====\n")
    partial = service.refresh_index("review/Proof.tla")
    assert partial.completeness == "partial"
    assert service.get_definition("Proof!NewClaim").items
    references = service.get_references("Proof!NewClaim", context_id=contexts["review/Caller.tla"])
    assert any(item["source"]["name"] == "Check" for item in references.items)
    matches = service.search_symbols("Claim").items
    assert {item["snapshot_id"] for item in matches} == {first.snapshot_id, partial.snapshot_id}
    stale, = [item for item in matches if item["stale"]]
    assert stale["name"] == "OtherClaim" and stale["snapshot_id"] == first.snapshot_id
    assert service.get_definition(stale["id"], stale["snapshot_id"], stale["context_id"]).items
    assert "review/Other.tla" in stale["warning"]
    pinned = service.search_symbols("OtherClaim", partial.snapshot_id)
    assert not pinned.items and pinned.query_coverage.status == "unknown"
    assert any(m["status"] == "pending" for m in pinned.module_freshness)
    page = service.search_symbols("Claim", limit=1)
    assert page.next_cursor
    assert service.refresh_index().snapshot_id == partial.snapshot_id
    with pytest.raises(ValueError, match="cursor"):
        service.search_symbols("Claim", limit=1, cursor=page.next_cursor)
    assert not service.search_symbols("OtherClaim").items
    assert service.search_symbols("OldClaim", first.snapshot_id).items
    assert not service.search_symbols("NewClaim", first.snapshot_id).items


def test_candidate_changes_only_affect_importers(config):
    from tla_mcp.main import WorkspaceService

    root = config.root
    src, lib = root / "src", root / "lib"
    src.mkdir()
    lib.mkdir()
    config = replace(config, source_roots=(Path("src"),), module_search_paths=(Path("lib"),))
    (lib / "Shared.tla").write_text("---- MODULE Shared ----\nValue == TRUE\n====\n")
    (src / "Proof.tla").write_text("---- MODULE Proof ----\nEXTENDS Shared\nUse == Value\n====\n")
    (src / "Numbers.tla").write_text("---- MODULE Numbers ----\nEXTENDS Naturals\nUse == 1 + 1\n====\n")
    (src / "Other.tla").write_text("---- MODULE Other ----\nTHEOREM OtherClaim == TRUE\n====\n")
    service = WorkspaceService(config)
    first = service.refresh_index()
    contexts = {item["root_module"]: item["context_id"] for item in first.items}
    (src / "Unrelated.tla").write_text("---- MODULE Unrelated ----\nNew == TRUE\n====\n")
    missing = service.search_symbols("Missing", context_id=contexts["src/Other.tla"])
    assert missing.stale is False
    assert missing.absence == ("absent" if config.toolchain.sany_helper else "unknown")
    assert missing.module_freshness[0]["status"] == "current"
    assert {m["path"] for m in service.search_symbols("Missing").module_freshness
            if m["status"] != "current"} == {"src/Unrelated.tla"}
    (src / "Shared.tla").write_text("---- MODULE Shared ----\nValue == FALSE\n====\n")
    (src / "Naturals.tla").write_text("---- MODULE Naturals ----\nOther == TRUE\n====\n")
    changed = service.search_symbols("Missing")
    stale = {m["path"]: m["changed_inputs"] for m in changed.module_freshness if m["status"] == "stale"}
    assert stale == {"src/Proof.tla": ["src/Shared.tla"], "src/Numbers.tla": ["src/Naturals.tla"]}
    assert not service.search_symbols("OtherClaim", context_id=contexts["src/Other.tla"]).items[0]["stale"]
