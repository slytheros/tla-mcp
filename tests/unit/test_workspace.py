"""Workspace identities and the approved source and library boundary."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from tla_mcp.config import load_config
from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.workspace import capture, capture_workspace, discover


def write_module(path: Path, body: str = "Value == 1") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---- MODULE {path.stem} ----\n{body}\n====\n")
    return path


@pytest.fixture
def config(tmp_path):
    write_module(tmp_path / "specs" / "A.tla")
    return WorkspaceConfig(root=tmp_path, source_roots=(Path("specs"),))


def snapshot(config):
    return capture(config, discover(config))


def test_same_contents_and_context_are_deterministic(config):
    first = snapshot(config)
    path = config.root / "specs/A.tla"
    path.touch()
    assert snapshot(config) == first
    assert dict(first.source_digests) == {"specs/A.tla": sha256(path.read_bytes()).hexdigest()}
    assert len(first.id) == 64


def test_combined_capture_matches_independent_discovery_and_capture(config):
    library = config.root / "lib"
    write_module(library / "Library.tla")
    config = replace(config, module_search_paths=(library,))
    contexts, captured = capture_workspace(config)
    assert contexts == discover(config)
    assert captured == capture(config, contexts)


def test_edit_changes_snapshot_identity(config):
    first = snapshot(config)
    write_module(config.root / "specs/A.tla", "Value == 2")
    second = snapshot(config)
    assert second.id != first.id
    assert second.workspace_id == first.workspace_id


def test_ordered_library_paths_and_library_contents_change_identity(config):
    for directory in ("one", "two"):
        write_module(config.root / directory / "Lib.tla")
    first_config = replace(config, module_search_paths=(Path("one"), Path("two")))
    reversed_config = replace(first_config, module_search_paths=(Path("two"), Path("one")))
    first = snapshot(first_config)
    assert snapshot(reversed_config).id != first.id
    assert discover(first_config)[0].ordered_library_paths == (
        config.root / "specs",
        config.root / "one",
        config.root / "two",
    )
    write_module(config.root / "two/Lib.tla", "Value == 2")
    assert snapshot(first_config).id != first.id


def test_same_named_modules_under_distinct_roots(config):
    write_module(config.root / "other/A.tla")
    config = replace(config, source_roots=(Path("specs"), Path("other")))
    contexts = discover(config)
    assert [c.root_module for c in contexts] == ["other/A.tla", "specs/A.tla"]
    assert len({c.id for c in contexts}) == 2
    assert dict(snapshot(config).source_digests).keys() == {"specs/A.tla", "other/A.tla"}


def test_rename_and_deletion_change_manifest(config):
    first = snapshot(config)
    source = config.root / "specs/A.tla"
    source.rename(source.with_name("B.tla"))
    second = snapshot(config)
    assert first.id != second.id
    assert dict(second.source_digests).keys() == {"specs/B.tla"}
    source.with_name("B.tla").unlink()
    third = snapshot(config)
    assert third.id != second.id
    assert third.source_digests == ()


@pytest.mark.parametrize("path", [Path("missing"), Path("specs/A.tla"), Path("../")])
def test_invalid_source_roots_rejected(config, path):
    with pytest.raises(ValueError):
        discover(replace(config, source_roots=(path,)))


@pytest.mark.parametrize("kind", ["file", "directory", "configured_root", "library_root"])
def test_escaped_symlinks_rejected(config, tmp_path, kind):
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    external = write_module(outside / "Outside.tla")
    link = config.root / "specs" / ("outside.tla" if kind == "file" else "outside")
    link.symlink_to(external if kind == "file" else outside)
    if kind == "configured_root":
        config = replace(config, source_roots=(link,))
    if kind == "library_root":
        config = replace(config, module_search_paths=(link.relative_to(config.root),))
    with pytest.raises(ValueError):
        discover(config)


def test_explicit_external_library_is_inventoried(config, tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-lib")
    source = write_module(outside / "Lib.tla")
    config = replace(config, module_search_paths=(outside,))
    first = snapshot(config)
    assert dict(first.source_digests)["library://0/Lib.tla"] == sha256(source.read_bytes()).hexdigest()
    source.write_text("changed")
    assert snapshot(config).id != first.id


def test_config_and_tool_content_change_identity(config):
    jar = config.root / "tool.jar"
    jar.write_bytes(b"one")
    config = replace(config, toolchain=ToolchainConfig(tla2tools_jar=jar))
    first = snapshot(config)
    jar.write_bytes(b"two")
    second = snapshot(config)
    assert second.toolchain_digest != first.toolchain_digest
    assert second.id != first.id
    cfg = config.root / "specs/A.cfg"
    cfg.write_text("CONSTANT Value = 1")
    assert snapshot(config).id != second.id


def test_stale_contexts_rejected(config):
    contexts = discover(config)
    write_module(config.root / "specs/B.tla")
    with pytest.raises(ValueError, match="contexts"):
        capture(config, contexts)


def test_contained_symlink_is_inventoried(config):
    source = config.root / "specs/A.tla"
    (config.root / "specs/Alias.tla").symlink_to(source)
    assert dict(snapshot(config).source_digests).keys() == {"specs/A.tla", "specs/Alias.tla"}


def test_load_project_configuration(config):
    (config.root / "specs/lib").mkdir()
    (config.root / ".tla-mcp.toml").write_text("""schema_version = 1
source_roots = ["specs"]
module_search_paths = ["specs/lib"]
[execution]
timeout_seconds = 30
""")
    loaded = load_config(config.root, execution_limits=ExecutionLimits(timeout_seconds=60))
    assert loaded.source_roots == (config.root / "specs",)
    assert loaded.module_search_paths == (config.root / "specs/lib",)
    assert loaded.execution_limits.timeout_seconds == 30
    assert not loaded.execution_limits.enabled


@pytest.mark.parametrize(
    "contents",
    [
        "schema_version = 2",
        'source_roots = "specs"',
        'module_search_paths = ["/tmp"]',
        "[execution]\nenabled = true",
        "[execution]\ntimeout_seconds = 0",
        '[toolchain]\njava = "/bin/sh"',
    ],
)
def test_project_cannot_expand_authority(config, contents):
    (config.root / ".tla-mcp.toml").write_text(contents)
    with pytest.raises(ValueError):
        load_config(config.root)


def test_external_library_namespace_cannot_hide_workspace_file(config, tmp_path):
    source = write_module(config.root / "library:0/A.tla")
    outside = tmp_path.parent / (tmp_path.name + "-lib")
    write_module(outside / "A.tla")
    config = replace(config, source_roots=(Path("library:0"),), module_search_paths=(outside,))
    first = snapshot(config)
    assert len(first.source_digests) == 2
    source.write_text("changed")
    assert snapshot(config).id != first.id


def test_root_module_symlink_inventories_effective_module_directory(config):
    target = write_module(config.root / "other/Root.tla", "EXTENDS Dep")
    dependency = write_module(config.root / "other/Dep.tla")
    (config.root / "specs/Root.tla").symlink_to(target)
    first = snapshot(config)
    context = next(c for c in discover(config) if c.root_module == "specs/Root.tla")
    assert context.ordered_library_paths[0] == target.parent
    assert "other/Dep.tla" in dict(first.source_digests)
    dependency.write_text("changed")
    assert snapshot(config).id != first.id


def test_project_configuration_must_be_regular_file(config):
    (config.root / ".tla-mcp.toml").mkdir()
    with pytest.raises(ValueError, match="file"):
        load_config(config.root)
