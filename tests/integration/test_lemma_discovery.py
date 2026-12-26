"""Candidate ranking and proof context through SANY and the persistent index."""
import os
import shutil
from pathlib import Path

import pytest

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.main import WorkspaceService
from tla_mcp.toolchain import discover_toolchain


@pytest.fixture
def service(sany_helper, tmp_path):
    tc, errors = discover_toolchain()
    if tc is None:
        if os.environ.get('TLA_MCP_REQUIRE_TOOLCHAIN') == '1':
            pytest.fail('; '.join(errors))
        pytest.skip('; '.join(errors))
    (tmp_path / 'Example.tla').write_text(r"""---- MODULE Example ----
EXTENDS Naturals
P(x) == x > 0
S == 1..5
ASSUME Assumption == P(1)
THEOREM Relevant == \A x \in S : P(x)
THEOREM Distractor == \E y \in S : y = 2
THEOREM Unrelated == 1 = 1
THEOREM Other == P(1)
PROOF
  <1>1. P(1) BY DEF P
  <1>2. QED BY <1>1
THEOREM Nested == ASSUME P(1) PROVE P(1)
PROOF
  <1>1. P(1) BY DEF P
  <1>2. ASSUME P(1) PROVE P(1)
    <2>1. P(1) BY <1>1 DEF P
    <2>2. QED BY <2>1
  <1>3. QED BY <1>2
====
""")
    tools = ToolchainConfig(Path(shutil.which(tc.java) or tc.java).resolve(), tc.jar, sany_helper=sany_helper)
    service = WorkspaceService(WorkspaceConfig(tmp_path, toolchain=tools,
                                               execution_limits=ExecutionLimits(enabled=True)))
    assert service.refresh_index().completeness != 'unavailable'
    return service


def test_rank_formula_features_and_heuristic_provenance(service):
    page = service.find_lemmas(r'\A z \in S : P(z)')
    assert page.items[0]['symbol']['name'] == 'Relevant'
    assert all(item['provenance'] == 'heuristic' for item in page.items)
    assert 'normalized_formula' in page.items[0]['match_reasons']
    assert 'exact_operators' in page.items[0]['match_reasons']
    assert all(item['symbol']['kind'] == 'theorem' for item in page.items)
    first = service.find_lemmas(r'\A z \in S : P(z)', limit=1)
    assert first.next_cursor
    second = service.find_lemmas(r'\A z \in S : P(z)', limit=1, cursor=first.next_cursor)
    assert second.items != first.items


def test_actual_export_retains_nested_proof_context(service):
    page = service.get_proof_context('Example!<2>1')
    roles = {(item['role'], item['symbol']['name']) for item in page.items}
    assert ('parent', '<1>2') in roles
    assert ('ancestor', 'Nested') in roles
    assert ('visible_hypothesis', '<1>1') in roles
    assert ('visible_hypothesis', 'Assumption') in roles
    assert ('citation', '<1>1') in roles
    assert ('definition_expansion', 'P') in roles
    assert any(item['text'] == 'P(1)' for item in page.items if item['role'] == 'theorem_hypothesis')
    assert {item['symbol']['name'] for item in page.items if item['role'] == 'theorem_hypothesis'} == {
        'Nested', '<1>2',
    }
    assert any(d['code'] == 'obligation_hypotheses_unavailable' for d in page.diagnostics)


def test_ambiguous_steps_and_historical_source(service):
    ambiguous = service.get_proof_context('Example!<1>1')
    assert len(ambiguous.items) == 2
    assert any(d['code'] == 'ambiguous_selector' for d in ambiguous.diagnostics)
    for step in ambiguous.items:
        resolved = service.get_proof_context(step['id'])
        assert resolved.items[0]['symbol']['id'] == step['id']
    old = service.get_proof_context('Example!<2>1')
    path = service.config.root / 'Example.tla'
    path.write_text(path.read_text().replace('ASSUME P(1) PROVE P(1)', 'ASSUME TRUE PROVE P(1)'))
    service.refresh_index()
    historical = service.get_proof_context('Example!<2>1', snapshot_id=old.snapshot_id)
    assert historical.stale
    assert historical.items == old.items
    assert any(item['text'] == 'TRUE' for item in service.get_proof_context('Example!<2>1').items
               if item['role'] == 'theorem_hypothesis')
