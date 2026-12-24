"""Read the pinned SlytherOS navigation inputs without executing project scripts."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from hashlib import file_digest, sha256
from pathlib import Path

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig

CORPUS = Path(__file__).with_name("corpus.json")
POLICY = ("tools/toolchain.lock.json", "models/verification-contract.json", "scripts/formal_checks.py")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        raise ValueError(f"Cannot inspect corpus Git checkout: {result.stderr.strip()}")
    return result.stdout


@dataclass(frozen=True)
class Suite:
    name: str
    roots: tuple[str, ...]
    search_suites: tuple[str, ...]
    negative_controls: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class CorpusManifest:
    revision: str
    inputs: tuple[tuple[str, str], ...]
    suites: tuple[Suite, ...]
    jar_sha256: str
    tlaps_sha256: str
    experimental_roots: tuple[str, ...]
    capabilities: tuple[str, ...] = ("SANY XML navigation", "source proof context", "heuristic lemma retrieval")


def _suite(name: str, inventories: dict) -> Suite:
    # Follow the same authored import closure used to derive search_suites in formal_checks.py.
    data = inventories[name]
    available = {}

    def add(dependency: str, ancestors: frozenset[str]):
        if dependency in ancestors:
            raise ValueError(f"Cyclic suite dependency: {dependency}")
        inventory = inventories[dependency]
        for module, entry in inventory["modules"].items():
            previous = available.setdefault(module, (dependency, entry))
            if previous[0] != dependency:
                raise ValueError(f"Ambiguous suite module: {module}")
        for child in inventory.get("dependencies", ()):
            add(child, ancestors | {dependency})

    add(name, frozenset())
    pending = list(data["modules"])
    visited = set()
    required = set()
    while pending:
        module = pending.pop()
        if module not in visited:
            visited.add(module)
            source, entry = available[module]
            required.add(source)
            pending.extend(imported for imported in entry["imports"] if imported in available)
    roots = tuple(sorted(f"models/{name}/{entry['file']}" for entry in data["modules"].values()))
    negatives = tuple(sorted((case["id"], case["kind"], case["expect"]) for case in data["cases"]
                             if case["expect"] != "pass"))
    return Suite(name, roots, tuple(sorted(required - {name})), negatives)


def manifest_digest(inputs: tuple[tuple[str, str], ...]) -> str:
    return sha256(json.dumps(inputs, separators=(",", ":")).encode()).hexdigest()


def prepare_corpus(root: Path, revision: str) -> CorpusManifest:
    root = root.resolve(strict=True)
    spec = read_json(CORPUS)
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or revision != spec["revision"]:
        raise ValueError("Wrong pinned corpus revision")
    if _git(root, "rev-parse", "--show-toplevel").strip() != str(root):
        raise ValueError("Corpus root must be the checkout root")
    if _git(root, "rev-parse", "HEAD").strip() != revision:
        raise ValueError("Wrong corpus checkout revision")
    if _git(root, "status", "--porcelain", "--untracked-files=all", "--", "models", *POLICY):
        raise ValueError("Dirty benchmark input")
    tracked = tuple(sorted(_git(root, "ls-tree", "-r", "--name-only", "-z", revision, "--",
                                "models", *POLICY).rstrip("\0").split("\0")))
    observed = {path.relative_to(root).as_posix() for path in (root / "models").rglob("*")
                if path.suffix in {".tla", ".cfg"} or path.name == "inventory.json"}
    if observed != {name for name in tracked if Path(name).suffix in {".tla", ".cfg"}
                    or Path(name).name == "inventory.json"}:
        raise ValueError("Dirty benchmark input: source or inventory set differs")

    def input_digest(name: str) -> tuple[str, str]:
        path = root / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError(f"Expected regular benchmark input: {name}")
        return name, digest(path)

    inputs = tuple(map(input_digest, tracked))
    if manifest_digest(inputs) != spec["inputs_sha256"]:
        raise ValueError("Dirty benchmark input: content digest differs")
    tool_lock = read_json(root / POLICY[0])["formal"]["prebuilt"]
    jar_hash = tool_lock["archives"]["tla2tools.jar"]["sha256"]
    inventories = {name: read_json(root / f"models/{name}/inventory.json") for name in spec["suites"]}
    suites = tuple(_suite(name, inventories) for name in spec["suites"])
    experiments = tuple(name for name, _ in inputs if name.startswith("models/experiments/")
                        and name.endswith(".tla"))
    return CorpusManifest(revision, inputs, suites, jar_hash, spec["tlaps_sha256"], experiments)


def validate_tools(manifest: CorpusManifest, jar: Path, tlaps: Path) -> None:
    for label, path, expected in (("tla2tools", jar, manifest.jar_sha256), ("TLAPS", tlaps, manifest.tlaps_sha256)):
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"Mismatched {label} digest: {path}")


def suite_config(root: Path, suite: Suite, state: Path, java: Path, jar: Path, library: Path,
                 limits: ExecutionLimits) -> WorkspaceConfig:
    return WorkspaceConfig(root=root, source_roots=(Path("models") / suite.name,),
                           module_search_paths=tuple(Path("models") / name for name in suite.search_suites)
                           + (library,), toolchain=ToolchainConfig(java, jar), state_dir=state,
                           execution_limits=limits)
