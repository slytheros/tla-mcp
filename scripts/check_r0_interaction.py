"""Check the hand-reviewed R0 oracle for the pinned interaction theorem."""
import argparse
import hashlib
import json
import resource
from pathlib import Path
from tempfile import TemporaryDirectory

from tla_mcp.adapters.sany import walk_xml
from tla_mcp.domain import DiagnosticCode, SourceSpan
from tla_mcp.toolchain import Status, discover_toolchain, run_analysis

SUITE_DIGEST = "9257fee4515ebaf0e556486094f57e6ed3ac7f131902269bd78de0b59945ee3b"
THEOREM_DIGEST = "e5cfa85de164d49f2a78df0ad3949c9b6c0e4dc602cfeab164272d9ed154a82d"
TLAPS_DIGEST = "9afe54984062748a0568966434cc0945d682f8cd89fdbc38f73b5579751b0c55"
THEOREM = "ReceiveChronologyProof"
ORACLE = (
    ("AdvanceProof", "AdvanceChronology", 8, 9), ("ProducerProof", "PublishChronology", 8, 28),
    ("ProducerProof", "MakeAvailableChronology", 8, 47), ("CaptureProof", "CaptureChronology", 8, 72),
    ("CaptureProof", "ReconcileChronology", 9, 4), ("OfferProof", "OfferChronology", 9, 25),
    ("FrameProof", "CancelChronology", 9, 42), ("FrameProof", "ReuseChronology", 9, 60),
    ("FrameProof", "NotifyChronology", 9, 77), ("Proof", "StutterChronology", 10, 4),
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("interaction", type=Path)
    parser.add_argument("tlaps", type=Path, help="Pinned upstream TLAPS.tla")
    args = parser.parse_args()
    suite = args.interaction.resolve()
    library = args.tlaps.resolve()
    source = suite / f"{THEOREM}.tla"
    source_hashes = {path.name: digest(path) for path in sorted(suite.glob("*.tla"))}
    manifest = "".join(f"{name} {value}\n" for name, value in source_hashes.items())
    assert hashlib.sha256(manifest.encode()).hexdigest() == SUITE_DIGEST, "Unexpected interaction corpus"
    assert digest(source) == THEOREM_DIGEST, "Unexpected theorem revision"
    assert digest(library) == TLAPS_DIGEST, "Unexpected TLAPS library"
    tc, errors = discover_toolchain()
    assert tc is not None, errors
    with TemporaryDirectory() as temporary:
        xml = Path(temporary) / "interaction.xml"
        outcome = run_analysis(tc, source, (suite, library.parent), xml)
        assert outcome.status == Status.OK, outcome.stderr_tail
        java_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        result = walk_xml(xml, body_ref_sink=lambda ref: None)
        symbols = {s.uid: s for s in result.symbols}
        (proof,) = [p for p in result.proofs if p.theorem_sid == f"{THEOREM}!PreserveChronology"]
        theorem = next(s for s in result.symbols if s.sid == proof.theorem_sid)
        assert theorem.span == SourceSpan(THEOREM, 7, 1, 10, 51)
        assert proof.root_by_only
        facts = [f for f in proof.root_by_facts if f.kind == "theorem"]
        assert len(facts) == len(ORACLE)
        for fact, (module_suffix, name, line, column) in zip(facts, ORACLE, strict=True):
            assert fact.name == name
            assert symbols[fact.uid].sid == f"ReceiveChronology{module_suffix}!{name}"
            assert fact.span == SourceSpan(THEOREM, line, column, line, column + len(name))
        assert [f.name for f in proof.root_by_facts if f.kind == "builtin"] == ["TRUE"]
        assert [d.name for d in proof.root_by_defs] == ["Next", "SupplyEpisode"]
        assert [symbols[d.uid].sid for d in proof.root_by_defs] == ["Receive!Next", "Receive!SupplyEpisode"]
        assert all(d.span is None and d.clause_span is not None for d in proof.root_by_defs)
        assert any(d.code == DiagnosticCode.PROOF_DEF_LOCATION_UNAVAILABLE for d in result.diagnostics)
        assert result.stats["dangling_refs"] == result.stats["body_dangling_references"] == 0
        print(json.dumps({
            "oracle": "passed", "theorem_sha256": digest(source), "tlaps_sha256": digest(library),
            "suite_manifest_sha256": SUITE_DIGEST, "suite_sources": source_hashes,
            "java_seconds": outcome.duration_s, "java_peak_rss_kib": java_rss,
            "python_peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "stats": result.stats, "diagnostics": [d.message for d in result.diagnostics],
        }, indent=2))


if __name__ == "__main__":
    main()
