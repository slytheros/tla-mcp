"""Contract tests for the versioned R1 transport boundary."""
import json
from dataclasses import asdict

from tla_mcp.config import load_config
from tla_mcp.main import WorkspaceService


def test_unindexed_status_and_disabled_refresh(tmp_path):
    (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nX == TRUE\n====\n')
    service = WorkspaceService(load_config(tmp_path))
    status = service.workspace_status()
    assert status.schema_version == 1
    assert status.snapshot_id is None
    assert status.current_snapshot_id
    assert status.completeness == 'unavailable'
    missing = service.search_symbols('X', concise=True)
    assert missing.absence == 'unknown' and missing.refresh_state == 'disabled'
    assert missing.module_freshness[0]['path'] == 'Tiny.tla'
    assert missing.module_freshness[0]['status'] == 'unindexed'
    refreshed = service.refresh_index()
    assert refreshed.snapshot_id == status.current_snapshot_id
    assert refreshed.completeness == 'unavailable'
    assert refreshed.coverage_details[refreshed.context_ids[0]].bindings == 'unavailable'
    assert any(d['code'] == 'frontend_unavailable' for d in refreshed.diagnostics)
    assert json.loads(json.dumps(asdict(service.search_symbols('X'))))['items'] == []
    assert service.get_definition('X').query_coverage.status == 'unknown'
    (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nX == FALSE\n====\n')
    result = service.search_symbols('X')
    assert result.stale
    assert any(d['code'] == 'stale_snapshot' for d in result.diagnostics)


def test_status_keeps_published_context_and_historical_snapshot(tmp_path):
    source_root = tmp_path / 'src'
    source_root.mkdir()
    (tmp_path / '.tla-mcp.toml').write_text('source_roots = ["src"]\n')
    (source_root / 'Old.tla').write_text('---- MODULE Old ----\nX == TRUE\n====\n')
    service = WorkspaceService(load_config(tmp_path))
    refreshed = service.refresh_index()
    (source_root / 'Old.tla').rename(source_root / 'New.tla')
    status = service.workspace_status()
    assert status.stale
    assert 'stale_snapshot' in service.get_definition('Old!X').query_coverage.reasons
    assert status.items == refreshed.items
    assert {item['context_id'] for item in status.items} == set(status.context_ids)
    source_root.rename(tmp_path / 'moved')
    response = service.search_symbols('X', refreshed.snapshot_id)
    assert response.snapshot_id == refreshed.snapshot_id
    assert response.current_snapshot_id is None
    assert response.stale is None
    assert any(d['code'] == 'freshness_unavailable' for d in response.diagnostics)


def test_project_config_change_requires_restart_for_refresh(tmp_path):
    import pytest

    (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nX == TRUE\n====\n')

    def load():
        return load_config(tmp_path)

    service = WorkspaceService(load(), config_loader=load)
    refreshed = service.refresh_index()
    (tmp_path / '.tla-mcp.toml').write_text('[execution]\ntimeout_seconds = 30\n')
    status = service.workspace_status()
    assert status.snapshot_id == refreshed.snapshot_id
    assert status.current_snapshot_id is None
    assert any('configuration changed' in d['message'] for d in status.diagnostics)
    with pytest.raises(ValueError, match='restart'):
        service.refresh_index()


def test_r2_tools_preserve_unavailable_coverage_and_validate_bounds(tmp_path):
    import pytest

    (tmp_path / 'Tiny.tla').write_text('---- MODULE Tiny ----\nTHEOREM Claim == TRUE\n====\n')
    service = WorkspaceService(load_config(tmp_path))
    snapshot = service.refresh_index().snapshot_id
    for result in (service.get_proof_context('Claim'), service.find_lemmas('TRUE')):
        assert result.schema_version == 1
        assert result.snapshot_id == snapshot
        assert result.completeness == 'unavailable'
        assert not result.items
        assert any(d['code'] == 'frontend_unavailable' for d in result.diagnostics)
    for operation in (service.get_proof_context, service.find_lemmas):
        with pytest.raises(ValueError, match='limit'):
            operation('Claim', limit=201)
        with pytest.raises(ValueError):
            operation('  ')
