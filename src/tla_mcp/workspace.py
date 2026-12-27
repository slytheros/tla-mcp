"""Discover resolution contexts and capture deterministic source inventories."""

from __future__ import annotations

import json
import os
import re
import stat
from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import asdict, fields
from hashlib import file_digest, sha256
from pathlib import Path

from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import ResolutionContext, Snapshot, ToolchainConfig, WorkspaceConfig

_INPUT_SUFFIXES = {".tla", ".cfg"}


def _identity(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return sha256(encoded).hexdigest()


def _scan(directory: Path, boundary: Path, state: Path, ancestors: frozenset[Path] = frozenset()) -> Iterator[Path]:
    """Walk logical paths while checking every symlink against its approved tree."""
    canonical = contained_path(directory, boundary)
    if canonical.is_relative_to(state) or directory.name == ".git":
        return
    if canonical in ancestors:
        raise ValueError(f"Directory symlink cycle: {directory}")
    with os.scandir(canonical) as entries:
        children = sorted(entries, key=lambda entry: entry.name)
    for entry in children:
        path = directory / entry.name
        # A plain child of an approved canonical directory is already contained.
        # Resolve links explicitly, including links to ignored files.
        mode = entry.stat(follow_symlinks=False).st_mode
        resolved = canonical / entry.name
        if stat.S_ISLNK(mode):
            resolved = contained_path(resolved, boundary)
            mode = resolved.stat().st_mode
        if resolved.is_relative_to(state):
            continue
        if stat.S_ISDIR(mode):
            yield from _scan(path, boundary, state, ancestors | {canonical})
        elif path.suffix in _INPUT_SUFFIXES:
            if not stat.S_ISREG(mode):
                raise ValueError(f"Expected regular input file: {path}")
            yield path


def _source_files(config: WorkspaceConfig) -> tuple[Path, ...]:
    return tuple(sorted({path for root in config.source_roots for path in _scan(root, config.root, config.state_dir)}))


def _contexts(config: WorkspaceConfig, sources: tuple[Path, ...]) -> tuple[ResolutionContext, ...]:
    contexts = []
    for path in sources:
        if path.suffix != ".tla":
            continue
        module = path.relative_to(config.root).as_posix()
        target = contained_path(path, config.root)
        libraries = tuple(dict.fromkeys((target.parent, *config.module_search_paths)))
        context_id = _identity((str(config.root), module, str(target), libraries))
        contexts.append(ResolutionContext(context_id, module, libraries))
    return tuple(contexts)


def _implicit_libraries(config: WorkspaceConfig, contexts: tuple[ResolutionContext, ...]) -> tuple[Path, ...]:
    """Root-module directories outside the source trees, reached through symlinks."""
    return tuple(
        sorted(
            {
                context.ordered_library_paths[0]
                for context in contexts
                if not any(context.ordered_library_paths[0].is_relative_to(root) for root in config.source_roots)
            }
        )
    )


def discover(config: WorkspaceConfig) -> tuple[ResolutionContext, ...]:
    """Discover one analysis context per TLA+ file, including invalid source files."""
    config = validate_config(config)
    contexts = _contexts(config, _source_files(config))
    # Validate configured library trees as part of discovery as well as capture.
    for library in (*config.module_search_paths, *_implicit_libraries(config, contexts)):
        boundary = config.root if library.is_relative_to(config.root) else library
        tuple(_scan(library, boundary, config.state_dir))
    return contexts


def _hash_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _manifest(
    config: WorkspaceConfig, sources: tuple[Path, ...], contexts: tuple[ResolutionContext, ...]
) -> tuple[tuple[str, str], ...]:
    inputs = {path.relative_to(config.root).as_posix(): (path, config.root) for path in sources}
    for index, library in enumerate((*config.module_search_paths, *_implicit_libraries(config, contexts))):
        boundary = config.root if library.is_relative_to(config.root) else library
        for path in _scan(library, boundary, config.state_dir):
            if path.is_relative_to(config.root):
                name = path.relative_to(config.root).as_posix()
            else:
                name = f"library://{index}/{path.relative_to(library).as_posix()}"
            inputs[name] = (path, boundary)
    return tuple(
        (name, _hash_file(contained_path(path, boundary))) for name, (path, boundary) in sorted(inputs.items())
    )


def _toolchain_digest(toolchain: ToolchainConfig) -> str:
    tools = {}
    for field in fields(ToolchainConfig):
        path = getattr(toolchain, field.name)
        tools[field.name] = (str(path), _hash_file(path)) if path is not None else None
    return _identity(tools)


def workspace_identity(config: WorkspaceConfig) -> tuple[str, str]:
    """Return the workspace and configuration identities without capturing sources."""
    config = validate_config(config)
    config_digest = _identity(asdict(config))
    return _identity((str(config.root), config_digest)), config_digest


def capture(config: WorkspaceConfig, contexts: tuple[ResolutionContext, ...]) -> Snapshot:
    """Hash every candidate source/library input without assuming import resolution.

    The later semantic adapter must confirm actual resolved inputs before an
    index can publish this snapshot. The JAR digest covers bundled modules.
    """
    config = validate_config(config)
    sources = _source_files(config)
    if contexts != _contexts(config, sources):
        raise ValueError("Resolution contexts changed or do not belong to this workspace configuration")
    return _capture(config, sources, contexts)


def capture_workspace(config: WorkspaceConfig) -> tuple[tuple[ResolutionContext, ...], Snapshot]:
    """Discover contexts and capture their inputs from a single source inventory."""
    config = validate_config(config)
    sources = _source_files(config)
    contexts = _contexts(config, sources)
    return contexts, _capture(config, sources, contexts)


def _capture(
    config: WorkspaceConfig, sources: tuple[Path, ...], contexts: tuple[ResolutionContext, ...],
) -> Snapshot:
    source_digests = _manifest(config, sources, contexts)
    toolchain_digest = _toolchain_digest(config.toolchain)
    workspace_id, config_digest = workspace_identity(config)
    snapshot_id = _identity(
        (workspace_id, tuple(asdict(context) for context in contexts), source_digests, toolchain_digest)
    )
    return Snapshot(snapshot_id, workspace_id, source_digests, toolchain_digest, config_digest)


def source_tokens(text: str, *, include_comments: bool = False):
    """Yield source tokens with positions, optionally retaining comments."""
    token = re.compile(r'\(\*|\*\)|\\\*[^\n]*|"(?:\\.|[^"\\])*"|[A-Za-z_][A-Za-z_0-9]*|-{4,}|[^\s]')
    comment = re.compile(r"\(\*|\*\)")
    text = text.expandtabs(8)
    line_offsets = [0, *(m.end() for m in re.finditer(r"\n", text))]
    offset = 0
    while match := token.search(text, offset):
        value = match.group()
        offset = match.end()
        if value == "(*":
            depth = 1
            while depth and (end := comment.search(text, offset)):
                offset = end.end()
                depth += 1 if end.group() == "(*" else -1
            if depth:
                return
            if not include_comments:
                continue
            value = text[match.start():offset]
        elif value.startswith('"') or (value.startswith("\\*") and not include_comments):
            continue
        line = bisect_right(line_offsets, match.start())
        column = match.start() - line_offsets[line - 1] + 1
        yield value, line, column


def import_names(text: str) -> set[str]:
    """Find possible new imports for refresh scheduling, leaving resolution to SANY."""
    tokens = iter(token for token, _, _ in source_tokens(text))
    names = set()
    for token in tokens:
        if token in ("EXTENDS", "INSTANCE"):
            names.add(next(tokens, ""))
            if token == "EXTENDS":
                while next(tokens, None) == ",":
                    names.add(next(tokens, ""))
    return names
