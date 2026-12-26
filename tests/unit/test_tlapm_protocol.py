"""Toolbox v1 frames from the SlytherOS controls and malformed variants."""

from pathlib import Path

import pytest

from tla_mcp.adapters.tlapm import ProofSelection, command, parse_report

FIXTURES = Path(__file__).parents[1] / "fixtures/protocols"


def parse(name, module, lines=(0, 0)):
    return parse_report((FIXTURES / f"{name}.stderr").read_bytes(), ProofSelection(module, *lines), "test")


@pytest.mark.parametrize(
    "name,module,outcome,missing,omitted",
    [
        ("proof-positive", "ProofPositive.tla", "passed", 0, 0),
        ("proof-false", "FalseProof.tla", "proof_failed", 0, 0),
        ("proof-omitted", "OmittedProof.tla", "incomplete", 0, 1),
        ("proof-missing", "MissingProof.tla", "incomplete", 1, 0),
        ("prove-empty-selection", "StandardPositive.tla", "incomplete", 0, 0),
    ],
)
def test_controls(name, module, outcome, missing, omitted):
    report = parse(name, module)
    assert report.complete and report.outcome == outcome
    assert (report.missing, report.omitted) == (missing, omitted)
    assert report.tool_identity == "test"
    assert report.count == len(report.obligations)
    if name == "prove-empty-selection":
        assert "Empty" in report.diagnostic


def test_fallback_and_repeated_attempts():
    report = parse("prove-standard-fallback", "StandardFallback.tla")
    assert report.outcome == "passed"
    assert [(a.prover, a.status, a.reason) for a in report.obligations[0].attempts] == [
        ("smt", "failed", "false"), ("zenon", "proved", None)
    ]
    stream = (FIXTURES / "prove-standard-fallback.stderr").read_bytes().replace(b"prover:zenon", b"prover:smt")
    report = parse_report(stream, ProofSelection("StandardFallback.tla"), "test")
    assert [a.prover for a in report.obligations[0].attempts] == ["smt", "smt"]


def test_scoped_ids_fingerprints_and_freshness():
    stream = (FIXTURES / "proof-positive.stderr").read_bytes().replace(b"@!!id:2\n", b"@!!id:7\n")
    stream = stream.replace(b"@!!already:false", b"@!!fp:abc123\n@!!already:true", 1)
    stream = stream.replace(b"@!!already:false\n", b"", 1)
    report = parse_report(stream, ProofSelection("ProofPositive.tla", 3, 4), "test")
    assert report.outcome == "passed"
    assert [o.id for o in report.obligations] == [1, 7, 3]
    assert report.obligations[0].fingerprint == "abc123"
    assert [o.attempts[0].freshness for o in report.obligations] == ["cached", "unknown", "fresh"]
    assert parse("proof-positive", "ProofPositive.tla", (5, 6)).outcome == "tool_error"


@pytest.mark.parametrize("old,new", [
    (b"@!!END", b""),
    (b"@!!count:3", b"@!!count:4"),
    (b"@!!id:1", b"@!!id:2"),
    (b"@!!type:obligation", b"@!!type:unknown"),
    (b"@!!status:trivial", b"@!!status:pending"),
    (b"@!!already:false", b"@!!already:no"),
    (b"@!!loc:4:1:4:3", b"@!!loc:4:1:4:4"),
    (b"[INFO]: All 3 obligations proved.", b""),
    (b"[INFO]: All 3 obligations proved.", b"[ERROR]: 0/3 obligations failed."),
    (b"@!!prover:isabelle", b"@!!prover:" + b"x" * 70000),
    (b"@!!status:proved", b"@!!status:normalized"),
    (b"@!!already:false\n@!!obl:\n", b"@!!already:false\n@!!reason:\n"),
    (b"@!!prover:isabelle", b"@!!prover:isabelle\n@!!prover:smt"),
    (b"@!!BEGIN", b"\xff"),
])
def test_bad_protocol_never_passes(old, new):
    stream = (FIXTURES / "proof-positive.stderr").read_bytes().replace(old, new, 1)
    report = parse_report(stream, ProofSelection("ProofPositive.tla"), "test")
    assert report.outcome == "tool_error" and not report.complete


def test_truncated_and_unrecognised_streams():
    stream = (FIXTURES / "proof-positive.stderr").read_bytes()
    for bad in (stream[:stream.rindex(b"@!!END")], b"All 3 obligations proved.", stream + b"@!!BEGIN\n"):
        assert parse_report(bad, ProofSelection("ProofPositive.tla"), "test").outcome == "tool_error"


@pytest.mark.parametrize("reason,outcome", [
    (b"backend error", "tool_error"), (b"ls4 not found", "unavailable"), (b"timeout", "proof_failed"),
    (b"cannot handle temporal quantifiers", "unavailable"),
])
def test_backend_errors(reason, outcome):
    stream = (FIXTURES / "proof-false.stderr").read_bytes().replace(b"reason:false", b"reason:" + reason)
    report = parse_report(stream, ProofSelection("FalseProof.tla"), "test")
    assert report.outcome == outcome
    assert report.obligations[0].attempts[0].reason == reason.decode()


def test_interrupted_obligation():
    stream = (FIXTURES / "proof-false.stderr").read_bytes().replace(b"status:failed", b"status:interrupted")
    report = parse_report(stream, ProofSelection("FalseProof.tla"), "test")
    assert report.outcome == "incomplete" and not report.complete


def test_capabilities():
    help_text = "--toolbox\n--threads\n--printallobs\n--nofp\n"
    selection = ProofSelection("src/M.tla", 5, 9)
    args = command(Path("/approved/tlapm"), selection, help_text)
    assert args[-4:] == ["--toolbox", "5", "9", "M.tla"]
    assert "--strict" not in args
    args = command(Path("/approved/tlapm"), selection, help_text + "--strict\n--fpp\n")
    assert "--strict" in args and "--fpp" in args
    with pytest.raises(RuntimeError):
        command(Path("/approved/tlapm"), selection, "usage")
