"""Unit tests for the SANY XML streaming walker (:mod:`tla_mcp.adapters.sany`).

Expected counts were verified against tla2tools 1.7.4 ``XMLExporter`` output
and are the regression bar for the two-tier reference model: structural refs
(export/step/def/fact/only) are always materialised, body refs are retained
inline under ``max_body_references`` or streamed to ``body_ref_sink``.
"""

from __future__ import annotations

import json
import os
import resource
from pathlib import Path

import pytest

from tla_mcp.adapters import sany
from tla_mcp.domain import DiagnosticCode, result_from_json, to_jsonable

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "xml"
E_XML = FIXTURES / "E.xml"
F_XML = FIXTURES / "F.xml"
SMT_XML = FIXTURES / "smt.xml"

#: Scratch exports that live outside the repo; dependent tests skip when absent.
F3_XML = Path("/tmp/f3.xml")
CJF_XML = Path("/tmp/rt3/cjf.xml")


class TestEFixture:
    def test_counts(self) -> None:
        s = sany.walk_xml(E_XML).stats
        assert s["entries"] == 58
        assert s["symbols"] == 52
        assert s["references"] == 116
        assert s["anonymous_params"] == 3
        assert s["dangling_refs"] == 0
        assert s["missing_location"] == 0
        assert s["proofs"] == 1
        # Default cap, no sink: every body ref is kept inline.
        assert s["body_references"] == 72
        assert s["body_references_inline"] == 72
        assert s["body_references_streamed"] == 0
        assert s["body_references_dropped"] == 0
        assert s["body_dangling_references"] == 0

    def test_proof_outline(self) -> None:
        result = sany.walk_xml(E_XML)
        (proof,) = result.proofs
        assert proof.theorem_sid == "E!Thm"
        assert proof.has_proof_block
        # QED rides the last step of the innermost block.
        assert {st.name: st.is_qed for st in proof.steps} == {
            "<1>1": False,
            "<1>2": False,
            "<1>3": False,
            "<1>4": True,
        }
        # "<1>1. Base BY DEF Base": justifications live in defs; def_uid is
        # the step's own TheoremDefNode, not a justification target.
        assert [d.name for d in proof.steps[0].defs] == ["Base"]


class TestFFixture:
    def test_counts(self) -> None:
        s = sany.walk_xml(F_XML).stats
        assert s["entries"] == 62
        assert s["symbols"] == 54
        assert s["references"] == 124
        assert s["anonymous_params"] == 3
        assert s["dangling_refs"] == 0
        assert s["proofs"] == 1
        assert s["body_references"] == (
            s["body_references_inline"] + s["body_references_streamed"] + s["body_references_dropped"]
        )

    def test_proof_outline(self) -> None:
        result = sany.walk_xml(F_XML)
        (proof,) = result.proofs
        assert proof.theorem_sid == "F!Thm"
        assert len(proof.steps) == 5
        assert {st.name: st.is_qed for st in proof.steps}["<1>5"] is True
        # Facts reference other steps' TheoremDefNodes (their def_uid), kind "step".
        by_name = {st.name: st for st in proof.steps}
        assert [fr.kind for st in proof.steps for fr in st.facts] == ["step", "step"]
        assert by_name["<1>3"].facts[0].uid == by_name["<1>1"].def_uid
        assert by_name["<1>4"].facts[0].uid == by_name["<1>2"].def_uid


class TestSmtFixture:
    def test_counts(self) -> None:
        s = sany.walk_xml(SMT_XML).stats
        assert s["entries"] == 165
        assert s["symbols"] == 162
        assert s["references"] == 400
        assert s["anonymous_params"] == 13
        assert s["proofs"] == 3
        assert s["body_references"] == (
            s["body_references_inline"] + s["body_references_streamed"] + s["body_references_dropped"]
        )

    def test_proofs_have_no_steps_or_blocks(self) -> None:
        result = sany.walk_xml(SMT_XML)
        assert sum(len(p.steps) for p in result.proofs) == 0
        assert [p.has_proof_block for p in result.proofs] == [False, False, False]


class TestJsonRoundTrip:
    @pytest.mark.parametrize("path", [E_XML, F_XML, SMT_XML], ids=["E", "F", "smt"])
    def test_roundtrip_equal(self, path: Path) -> None:
        result = sany.walk_xml(path)
        assert result_from_json(json.dumps(to_jsonable(result))) == result


class TestBodyRefPolicy:
    def test_sink_streams_every_body_ref(self) -> None:
        collected: list[sany.BodyRef] = []
        result = sany.walk_xml(E_XML, body_ref_sink=collected.append)
        s = result.stats
        assert s["body_references_streamed"] == s["body_references"] == 72
        assert s["body_references_inline"] == 0
        assert len(collected) == 72
        # Only the 44 structural refs are materialised in references.
        assert s["references"] == 44
        assert s["dangling_refs"] == 0
        assert s["body_dangling_references"] == 0
        # QED detection happens before the tier split, so streaming must not
        # lose it (the $Qed ref is itself a body ref).
        assert {st.name: st.is_qed for st in result.proofs[0].steps}["<1>4"] is True

    def test_body_ref_field_order(self) -> None:
        collected: list[sany.BodyRef] = []
        sany.walk_xml(E_XML, body_ref_sink=collected.append)
        ref = collected[0]
        assert ref._fields == ("source_uid", "tag", "target_uid", "kind", "span")
        assert ref.source_uid and ref.target_uid
        assert ref.span and ref.span["filename"] == "E"

    def test_cap_zero_drops_all_body_refs_with_diagnostic(self) -> None:
        result = sany.walk_xml(E_XML, max_body_references=0)
        s = result.stats
        assert s["body_references_dropped"] == s["body_references"] == 72
        assert s["references"] == 44
        assert DiagnosticCode.BODY_REFERENCES_DROPPED in {d.code for d in result.diagnostics}

    def test_small_cap_bounds_inline_retention(self) -> None:
        result = sany.walk_xml(E_XML, max_body_references=10)
        s = result.stats
        assert s["body_references_inline"] == 10
        assert s["body_references_dropped"] == s["body_references"] - 10
        assert s["references"] == 54  # 44 structural + 10 inline


@pytest.mark.skipif(not F3_XML.exists(), reason="scratch export /tmp/f3.xml absent")
class TestF3InstanceFixture:
    def test_counts(self) -> None:
        s = sany.walk_xml(F3_XML).stats
        assert s["entries"] == 971
        assert s["symbols"] == 969
        assert s["references"] == 22915
        assert s["anonymous_params"] == 45
        assert s["dangling_refs"] == 0
        assert s["instances"] == 2
        assert s["body_references"] == 22185
        assert s["body_references_inline"] == 22185  # under the default cap

    def test_instances_and_mangled_operands(self) -> None:
        result = sany.walk_xml(F3_XML)
        by_iid = {i.iid: i for i in result.instances}
        assert sorted(by_iid) == ["FanoutStorage!Left#instance", "FanoutStorage!Right#instance"]
        for inst in by_iid.values():
            assert inst.module_name == "ChannelStore"
            assert len(inst.substitutions) == 23
        mangled = [sym for sym in result.symbols if sym.sid == "FanoutStorage!Left!CSKAcquiredRecord"]
        assert len(mangled) == 1
        assert mangled[0].arity == 5


@pytest.mark.skipif(
    not CJF_XML.exists() or not os.environ.get("TLA_MCP_SLOW"),
    reason="2 GB scratch export; set TLA_MCP_SLOW=1 with /tmp/rt3/cjf.xml present to run",
)
def test_cjf_constant_memory_budget() -> None:
    """PLAN.md budget: constant memory on the 2 GB CJF export (< 4 GiB RSS)."""
    result = sany.walk_xml(CJF_XML, body_ref_sink=lambda _ref: None)
    s = result.stats
    peak_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"CJF stats: {s}")
    print(f"PEAK_RSS_MIB={peak_mib:.0f}")
    assert s["body_references_streamed"] == s["body_references"]
    assert s["body_references_dropped"] == 0
    assert peak_mib < 4096

@pytest.mark.parametrize("records", [
    "sany-graph-1\tM\nentry\t1\tModuleNode\tM\t0\t0\t1\tM:1:1:2:4\n",
    "sany-graph-1\tM\nend\t2\n",
    "sany-graph-1\tM\nend\t1\nextra\n",
    "sany-graph-1\tM\nunknown\nend\t2\n",
    "sany-graph-1\tM\nentry\t1\tModuleNode\tM\t0\t0\t1\tM:2:1:1:4\nend\t2\n",
])
def test_reject_incomplete_or_invalid_helper_graph(tmp_path, records):
    graph = tmp_path / "graph.tsv"
    graph.write_text(records)
    with pytest.raises(ValueError):
        sany.read_graph(graph)


def test_graph_reader_retains_sany_warnings(tmp_path):
    graph = tmp_path / "graph.tsv"
    graph.write_text("sany-graph-1\tM\nentry\t1\tModuleNode\tM\t0\t0\t1\tM:1:1:2:4\n"
                     "warning\tV2FybmluZw==\nend\t3\n")
    result = sany.read_graph(graph)
    assert result.modules[0].is_root
    assert result.diagnostics[0].code == "sany_warning"
    assert result.diagnostics[0].message == "Warning"


@pytest.mark.parametrize("record", [
    "struct\t2\t1\ttheorem_definition\tM:3:1:3:10",
    "struct\t1\t2\tmodule_export\tM:3:1:3:10",
    "ref\t2\t1\ttheorem_definition\tuse\tM:3:1:3:10\t",
])
def test_reject_invalid_structural_facts(tmp_path, record):
    graph = tmp_path / "graph.tsv"
    graph.write_text(
        "sany-graph-4\tM\n"
        "entry\t1\tModuleNode\tM\t0\t0\t1\tM:1:1:6:4\n"
        "entry\t2\tTheoremNode\t\t0\t0\t1\tM:3:1:3:10\n"
        f"{record}\nbody\t1\nend\t5\n"
    )
    with pytest.raises(ValueError, match="structural fact"):
        sany.read_graph(graph)


def test_structural_facts_keep_sites_and_feed_exports(tmp_path):
    graph = tmp_path / "graph.tsv"
    graph.write_text(
        "sany-graph-4\tM\n"
        "entry\t1\tModuleNode\tM\t0\t0\t1\tM:1:1:6:4\n"
        "entry\t2\tTheoremDefNode\tT\t0\t0\t1\tM:3:1:3:10\n"
        "entry\t3\tTheoremNode\t\t0\t0\t1\tM:3:1:3:10\n"
        "struct\t1\t2\tmodule_export\tM:3:1:3:10\n"
        "struct\t3\t2\ttheorem_definition\tM:3:1:3:10\n"
        "body\t1\nend\t7\n"
    )
    result = sany.read_graph(graph)
    assert result.modules[0].export_uids == ("2",)
    assert result.scanned_owners == ("1",)
    assert not result.references
    assert [f.kind for f in result.structural_facts] == ["module_export", "theorem_definition"]
    assert result.structural_facts[0].span.end_column == 11
    assert result_from_json(json.dumps(to_jsonable(result))) == result
