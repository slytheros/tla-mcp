from dataclasses import replace

import pytest

from tla_mcp.domain import Snapshot
from tla_mcp.evidence import Freshness, evaluate_freshness, record
from tla_mcp.verification import VerificationRequest, VerificationResult


@pytest.fixture
def inputs():
    snapshot = Snapshot("snap", "ws", (("Main.tla", "a"), ("Lib.tla", "b"), ("Run.cfg", "c")), "tools", "config")
    request = VerificationRequest(snapshot.id, "tlc", "Main.tla", "Run.cfg")
    result = VerificationResult("job", snapshot.id, "passed", "tools", "c", {"exit_code": 0}, [])
    return snapshot, request, result


def test_freshness_covers_imports_configuration_and_tools(inputs):
    snapshot, request, result = inputs
    item = record(result, request, snapshot)
    assert item.kind == "finite-check"
    assert evaluate_freshness(item, snapshot) == Freshness.CURRENT
    for name in ("Lib.tla", "Run.cfg"):
        changed = dict(snapshot.source_digests)
        changed[name] = "other"
        assert evaluate_freshness(item, replace(snapshot, source_digests=tuple(sorted(changed.items())))) == "stale"
    for field in ("config_digest", "toolchain_digest", "id", "workspace_id"):
        assert evaluate_freshness(item, replace(snapshot, **{field: "other"})) == "stale"
    assert evaluate_freshness(item, snapshot, policy_identity="new") == "stale"
    assert evaluate_freshness(item, snapshot, runner_identity="new") == "stale"


def test_unknown_provenance_and_cache_are_independent(inputs):
    snapshot, request, result = inputs
    assert evaluate_freshness(record(result), snapshot) == "unknown"
    assert evaluate_freshness(record(replace(result, configuration_digest=None), request, snapshot), snapshot) == "unknown"
    proof = replace(result, configuration_digest=None, evidence={"complete": True, "cache": "cached"})
    item = record(proof, replace(request, tool="tlapm", configuration=None), snapshot)
    assert item.kind == "deductive-proof" and item.cache == "cached"
    assert not item.project_approved
    assert evaluate_freshness(item, snapshot) == "current"
    assert evaluate_freshness(replace(item, runner_identity=None), snapshot) == "unknown"
