"""Private verification artifacts and shared snapshot staging."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from tla_mcp.config import contained_path
from tla_mcp.domain import ResolutionContext, Snapshot, WorkspaceConfig


@dataclass(frozen=True, slots=True)
class StagedSource:
    path: str
    file: Path
    digest: str


class SnapshotInputMismatch(ValueError):
    """A staged source differs from the expected captured input."""


def stage_file(path: Path, logical: str, boundary: Path, manifest: dict[str, str], staged: Path) -> str:
    try:
        approved = contained_path(path, boundary)
        if not approved.is_file():
            raise ValueError(f"Expected regular input file: {path}")
        contents = approved.read_bytes()
    except (OSError, ValueError) as exc:
        raise SnapshotInputMismatch(f"Cannot read captured source {logical}: {exc}") from exc
    digest = sha256(contents).hexdigest()
    if manifest.get(logical) != digest:
        raise SnapshotInputMismatch(f"Source is missing from or changed since snapshot: {logical}")
    staged.write_bytes(contents)
    return digest


def stage_sources(
    config: WorkspaceConfig, context: ResolutionContext, snapshot: Snapshot, work: Path
) -> dict[str, StagedSource]:
    """Stage name resolution candidates in first-match order, verifying every byte."""
    manifest = dict(snapshot.source_digests)
    sources: dict[str, StagedSource] = {}

    def add(path: Path, logical: str, boundary: Path):
        staged = work / path.name
        digest = stage_file(path, logical, boundary, manifest, staged)
        sources[path.stem] = StagedSource(logical, staged, digest)

    root = config.root / context.root_module
    add(root, context.root_module, config.root)
    for library in context.ordered_library_paths:
        internal = library.is_relative_to(config.root)
        boundary = config.root if internal else library
        directory = (
            library.relative_to(config.root).as_posix()
            if internal
            else f"library://{config.module_search_paths.index(library)}"
        )
        # Stage the captured candidates, so a concurrent deletion cannot
        # silently alter the resolver's search order.
        for logical in manifest:
            parent, _, name = logical.rpartition("/")
            if (parent or ".") != directory or not name.endswith(".tla"):
                continue
            path = library / name
            if path.stem in sources:
                continue
            add(path, logical, boundary)
    return sources


def read_trace(path: Path, offset: int, limit: int, total: int) -> tuple[list[dict], int | None]:
    """Bound the response while keeping the original, full state records on disk."""
    items = []
    size = 0
    with path.open("rb") as trace:
        for number, line in enumerate(trace):
            if number < offset:
                continue
            if len(items) == limit or (items and size + len(line) > 65536):
                break
            item = json.loads(line)
            if item["state"] != number + 1:
                raise ValueError("Counterexample state sequence is invalid")
            if len(line) > 65536:
                item["text"] = item["text"][:8192]
                item["truncated"] = True
            items.append(item)
            size += len(line)
        else:
            if offset + len(items) != total:
                raise ValueError("Counterexample artifact is incomplete")
    end = offset + len(items)
    return items, end if end < total else None
