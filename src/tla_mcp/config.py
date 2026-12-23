"""Validate approved workspace configuration and project input."""

from __future__ import annotations

import tomllib
from dataclasses import fields, replace
from pathlib import Path

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig


def resolve_path(path: Path, *, strict: bool = True) -> Path:
    try:
        return path.resolve(strict=strict)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Invalid path: {path}") from exc


def contained_path(path: Path, boundary: Path, *, strict: bool = True) -> Path:
    resolved = resolve_path(path, strict=strict)
    if not resolved.is_relative_to(boundary):
        raise ValueError(f"Path escapes approved directory {boundary}: {path}")
    return resolved


def _directory(root: Path, path: Path, *, allow_external: bool = False) -> Path:
    path = Path(path)
    if ".." in path.parts:
        raise ValueError(f"Parent traversal in configured directory: {path}")
    if allow_external and path.is_absolute() and not path.is_relative_to(root):
        resolved = resolve_path(path)
    else:
        resolved = contained_path(root / path, root)
    if not resolved.is_dir():
        raise ValueError(f"Expected directory: {resolved}")
    return resolved


def _tool_path(path: Path | None) -> Path | None:
    if path is None:
        return None
    path = Path(path)
    if not path.is_absolute():
        raise ValueError(f"Tool path must be absolute: {path}")
    resolved = resolve_path(path)
    if not resolved.is_file():
        raise ValueError(f"Expected tool file: {resolved}")
    return resolved


def _validate_limits(limits: ExecutionLimits) -> None:
    if type(limits.enabled) is not bool:
        raise ValueError("execution.enabled must be a boolean")
    for key in ("timeout_seconds", "max_workers", "memory_mib"):
        value = getattr(limits, key)
        if type(value) is not int or value <= 0:
            raise ValueError(f"execution.{key} must be a positive integer")


def validate_config(config: WorkspaceConfig) -> WorkspaceConfig:
    """Return canonical paths without creating directories or running tools.

    Absolute external library and state paths are approvals from the caller.
    Workspace-relative paths must stay inside the approved root.
    """
    root = resolve_path(Path(config.root))
    if not root.is_dir():
        raise ValueError(f"Expected workspace directory: {root}")
    if not config.source_roots:
        raise ValueError("At least one source root is required")
    sources = tuple(_directory(root, path) for path in config.source_roots)
    libraries = tuple(_directory(root, path, allow_external=True) for path in config.module_search_paths)
    state = Path(config.state_dir)
    if ".." in state.parts:
        raise ValueError(f"Parent traversal in state directory: {state}")
    if state.is_absolute() and not state.is_relative_to(root):
        state = resolve_path(state, strict=False)
    else:
        state = contained_path(root / state, root, strict=False)
    if state.exists() and not state.is_dir():
        raise ValueError(f"Expected state directory: {state}")
    if any(path.is_relative_to(state) for path in (*sources, *libraries, root)):
        raise ValueError("State directory must not contain a source, library or workspace root")
    toolchain = ToolchainConfig(
        **{field.name: _tool_path(getattr(config.toolchain, field.name)) for field in fields(ToolchainConfig)}
    )
    _validate_limits(config.execution_limits)
    return replace(
        config, root=root, source_roots=sources, module_search_paths=libraries, toolchain=toolchain, state_dir=state
    )


def _project_paths(data: dict, key: str, default: list[str]) -> tuple[Path, ...]:
    values = data.get(key, default)
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise ValueError(f"{key} must be an array of nonempty path strings")
    paths = tuple(Path(value) for value in values)
    if any(path.is_absolute() or ".." in path.parts for path in paths):
        raise ValueError(f"{key} must contain workspace-relative paths")
    return paths


def load_config(
    root: Path,
    *,
    toolchain: ToolchainConfig | None = None,
    state_dir: Path = Path(".tla-mcp-state"),
    execution_limits: ExecutionLimits | None = None,
) -> WorkspaceConfig:
    """Read optional project TOML, with tool paths and execution authority supplied by the client."""
    toolchain = toolchain if toolchain is not None else ToolchainConfig()
    execution_limits = execution_limits if execution_limits is not None else ExecutionLimits()
    root = resolve_path(Path(root))
    project_file = root / ".tla-mcp.toml"
    data = {}
    if project_file.exists() or project_file.is_symlink():
        project_file = contained_path(project_file, root)
        if not project_file.is_file():
            raise ValueError(f"Expected project configuration file: {project_file}")
        with project_file.open("rb") as stream:
            data = tomllib.load(stream)
    if type(data.get("schema_version", 1)) is not int or data.get("schema_version", 1) != 1:
        raise ValueError("Unsupported workspace configuration schema_version")
    if set(data) - {"schema_version", "source_roots", "module_search_paths", "execution"}:
        raise ValueError("Unknown or client-only project configuration field")
    execution = data.get("execution", {})
    if not isinstance(execution, dict) or set(execution) - {field.name for field in fields(ExecutionLimits)}:
        raise ValueError("Invalid execution configuration")
    limits = replace(execution_limits, **execution)
    _validate_limits(execution_limits)
    _validate_limits(limits)
    if any(getattr(limits, field.name) > getattr(execution_limits, field.name) for field in fields(ExecutionLimits)):
        raise ValueError("Project configuration may only narrow approved execution limits")
    return validate_config(
        WorkspaceConfig(
            root=root,
            source_roots=_project_paths(data, "source_roots", ["."]),
            module_search_paths=_project_paths(data, "module_search_paths", []),
            toolchain=toolchain,
            state_dir=state_dir,
            execution_limits=limits,
        )
    )
