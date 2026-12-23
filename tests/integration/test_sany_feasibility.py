"""R0 semantic oracles against a live, explicitly configured SANY exporter."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from tla_mcp.adapters.sany import walk_xml
from tla_mcp.domain import DiagnosticCode, RefKind, SourceSpan
from tla_mcp.toolchain import Status, discover_toolchain, run_analysis, run_check

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "semantics"


@pytest.fixture(scope="module")
def toolchain():
    tc, errors = discover_toolchain()
    if tc is None:
        message = "; ".join(errors)
        if os.environ.get("TLA_MCP_REQUIRE_TOOLCHAIN") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return tc


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def semantic_xml(toolchain, runtime):
    source = FIXTURES / "SemanticTest.tla"
    checked = run_check(toolchain, source, (FIXTURES,))
    assert checked.status == Status.OK, checked.stdout_tail + checked.stderr_tail
    xml = runtime / "semantic.xml"
    outcome = run_analysis(toolchain, source, (FIXTURES,), xml)
    assert outcome.status == Status.OK, outcome.stderr_tail
    return xml


def test_export_preserves_bindings_and_locations(semantic_xml):
    result = walk_xml(semantic_xml)
    symbols = {s.sid: s for s in result.symbols}
    assert symbols["A!Same"].span == SourceSpan("A", 3, 1, 3, 17)
    assert symbols["B!Same"].span == SourceSpan("B", 3, 1, 3, 17)
    refs = {r.target_sid: r for r in result.references if r.source_sid == "SemanticTest!MainOp"}
    for target, start, end in [("IA!Same", 11, 21), ("IB!Same", 24, 34), ("C1!Count", 37, 45), ("C2!Count", 48, 56)]:
        sid = f"SemanticTest!{target}"
        assert refs[sid].target_uid == symbols[sid].uid
        assert refs[sid].span == SourceSpan("SemanticTest", 7, start, 7, end)
    by_uid = {symbol.uid: symbol for symbol in result.symbols}
    for caller, callee, span in [
        ("LocalUser", "LocalHelper", SourceSpan("SemanticTest", 9, 17, 9, 31)),
        ("OuterOp", "InnerInnerOp", SourceSpan("SemanticTest", 12, 53, 12, 77)),
        ("OuterOp", "InnerOp", SourceSpan("SemanticTest", 12, 66, 12, 76)),
        ("NestedLetTest", "OuterOp", SourceSpan("SemanticTest", 13, 6, 13, 16)),
    ]:
        assert any(
            r.source_sid == f"SemanticTest!{caller}"
            and r.target_uid == symbols[f"SemanticTest!{callee}"].uid
            and r.span == span for r in result.references
        )
    assert any(r.source_sid == "SemanticTest!RecursiveSum" and r.target_sid == r.source_sid for r in result.references)
    for use, declaration in [(34, 23), (59, 48)]:
        (ref,) = [r for r in result.references if r.kind == RefKind.REFERENCE and r.target_name == "x"
                  and r.span == SourceSpan("SemanticTest", 14, use, 14, use + 1)]
        assert by_uid[ref.target_uid].span == SourceSpan("SemanticTest", 14, declaration, 14, declaration + 1)


def test_module_instance_substitutions(semantic_xml):
    instances = {i.name: i for i in walk_xml(semantic_xml).instances}
    first, second = instances["C1"], instances["C2"]
    assert first.iid != second.iid
    for instance, value in [(first, "5"), (second, "10")]:
        assert instance.module_name == "Counter"
        (subst,) = instance.substitutions
        assert subst.formal_sid == "Counter!MaxValue"
        assert subst.value_literals == (value,)


def test_proof_export_coverage(semantic_xml):
    result = walk_xml(semantic_xml)
    proofs = {p.theorem_sid: p for p in result.proofs}
    main = proofs["SemanticTest!MainThm"]
    first, second, qed = main.steps
    assert [s.name for s in main.steps] == ["<1>1", "<1>2", "<1>3"]
    assert [d.name for d in first.defs] == ["BaseFact"]
    assert [f.uid for f in second.facts] == [first.def_uid]
    assert [f.uid for f in qed.facts] == [second.def_uid]
    assert (first.by_only, second.by_only, qed.by_only) == (False, True, False)
    assert qed.is_qed
    root = proofs["SemanticTest!RootThm"]
    assert root.root_by_only
    assert [f.name for f in root.root_by_facts] == ["MainThm"]
    assert [d.name for d in root.root_by_defs] == ["BaseFact"]
    assert root.root_by_defs[0].span is None
    assert root.root_by_defs[0].clause_span is not None
    assert any(d.code == DiagnosticCode.PROOF_DEF_LOCATION_UNAVAILABLE for d in result.diagnostics)


def test_invalid_module_diagnostics(toolchain, runtime):
    outcome = run_analysis(toolchain, FIXTURES / "InvalidModule.tla", (FIXTURES,), runtime / "invalid.xml")
    assert outcome.status == Status.PARSE_ERROR, outcome.stderr_tail
    assert "Could not parse module InvalidModule" in outcome.stderr_tail


def test_no_library_paths(toolchain, runtime):
    outcome = run_analysis(toolchain, FIXTURES / "Counter.tla", (), runtime / "counter.xml")
    assert outcome.status == Status.OK, outcome.stderr_tail


def test_streaming_references(semantic_xml):
    inline = walk_xml(semantic_xml)
    collected = []
    streamed = walk_xml(semantic_xml, body_ref_sink=collected.append)
    assert len(collected) == inline.stats["body_references"] > 0
    assert streamed.stats["body_references_inline"] == 0
    assert streamed.stats["body_references_dropped"] == 0
    assert streamed.stats["body_references_streamed"] == len(collected)
    assert streamed.proofs == inline.proofs


@pytest.mark.parametrize("name, diagnostic", [
    ("InvalidLocal", "LocalHelper"), ("InvalidShadow", "Multiply-defined symbol 'x'"),
])
def test_invalid_scope(toolchain, runtime, name, diagnostic):
    outcome = run_check(toolchain, FIXTURES / f"{name}.tla", (FIXTURES,))
    assert outcome.status == Status.SEMANTIC_ERROR, outcome.stdout_tail + outcome.stderr_tail
    assert diagnostic in outcome.stdout_tail + outcome.stderr_tail


def test_configuration_properties(toolchain, runtime):
    from tla_mcp.toolchain import run_process

    command = [
        toolchain.java, *toolchain.java_opts, f"-DTLA-Library={FIXTURES}", "-cp", str(toolchain.jar),
        "tlc2.TLC", "-workers", "1", "-config", str(FIXTURES / "SemanticTest.cfg"),
        "-metadir", str(runtime / "states"), str(FIXTURES / "SemanticTest.tla"),
    ]
    outcome = run_process(toolchain, command, cwd=runtime)
    assert outcome.status == Status.OK, outcome.stdout_tail + outcome.stderr_tail
    assert "Model checking completed. No error has been found." in outcome.stdout_tail
