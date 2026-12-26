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
