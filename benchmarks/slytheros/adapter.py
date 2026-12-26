"""Read the pinned SlytherOS corpus and explicitly invoke its approved evidence verifier."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, replace
from hashlib import file_digest, sha256
from pathlib import Path

from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.evidence import RequirementLink

CORPUS = Path(__file__).with_name("corpus.json")
POLICY = ("tools/toolchain.lock.json", "models/verification-contract.json", "scripts/formal_checks.py")
ACCEPTANCE = "tools/formal/acceptance-policy.json"
RUNNER_INPUTS = {
    "scripts/formal_checks.py": "ae621dda2812e1962a985668c95b3f0bc7b039f9d8e919895373e94e1bae1a63",
    "scripts/formal_toolchain.py": "7db45417d9cec6bb971a4233af0dd0a4ac36d202b702a5038eec052e8c27921a",
    "scripts/toolchain.py": "8a995a9ec50b907ca9ee905841674b68327afe07172aa1446ab372df81c7f80d",
    ACCEPTANCE: "854aa9b62ca268cd2a9a50eaa866c14307c5c07cb95b02b7c54f33199df91ad5",
}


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


@dataclass(frozen=True)
class Project:
    root: Path
    corpus: CorpusManifest
    requirements: dict
    cases: dict
    inventories: dict
    links: tuple[RequirementLink, ...]
    model_refs: dict[str, tuple[str, ...]]
    configurations: dict[str, tuple[str, ...]]
    policy: dict


def _checked_file(root: Path, name: str) -> Path:
    path = root / name
    if path.resolve(strict=True) != path or not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Invalid project input: {name}")
    return path


def _check_runner(root: Path) -> None:
    for name, expected in RUNNER_INPUTS.items():
        if digest(_checked_file(root, name)) != expected:
            raise ValueError(f"Unrecognized SlytherOS runner or acceptance policy: {name}")


def load_project(root: Path) -> Project:
    """Read declared Doorstop links from the pinned front matter and retain exact inventory selections."""
    root = root.resolve(strict=True)
    corpus = prepare_corpus(root, read_json(CORPUS)["revision"])
    _check_runner(root)
    if _git(root, "status", "--porcelain", "--untracked-files=all", "--", "docs/requirements"):
        raise ValueError("Dirty SlytherOS requirement records")
    contract = read_json(root / POLICY[1])
    if contract["schema_version"] != 4:
        raise ValueError("Unsupported SlytherOS verification contract")
    inventories = {suite.name: read_json(root / f"models/{suite.name}/inventory.json") for suite in corpus.suites}
    links = []
    model_refs = {}
    configurations = {}
    for path in sorted((root / "docs/requirements").glob("*/*.md")):
        if not re.fullmatch(r"(?:FP|AC|TC|OTC|TTC)\d+", path.stem):
            continue
        header = _checked_file(root, str(path.relative_to(root))).read_text().split("---", 2)[1]
        if "active: true" not in header.splitlines() or "normative: true" not in header.splitlines():
            continue
        declared = re.search(r"(?m)^links:\n((?:- [^\n]+\n)+)", header)
        if declared:
            for name in re.findall(r"(?m)^- (\w+):", declared[1]):
                links.append(RequirementLink(name, path.stem))
        if path.stem.startswith("FP"):
            model_refs[path.stem] = tuple(re.findall(r"(?m)^- (\w+!\w+)$", header))
        elif path.stem.startswith("AC"):
            configurations[path.stem] = tuple(re.findall(r"(?m)^- (models/[^\n]+\.cfg)$", header))
    return Project(root, corpus, contract["requirements"], contract["cases"], inventories,
                   tuple(links), model_refs, configurations, read_json(root / ACCEPTANCE))


@dataclass(frozen=True)
class RetainedReport:
    report_digest: str
    suite: str
    mode: str
    passed: bool
    scoped: bool
    complete: bool
    cases: tuple[dict, ...]
    sources: dict[str, str]
    artifacts: dict[str, str]
    toolchain: dict
    requested_cases: tuple[str, ...] = ()
    runner_exit: int | None = None
    runner_message: str | None = None
    project_approved: bool = False


def read_report(directory: Path) -> RetainedReport:
    """Read a retained verdict without attributing acceptance to an unverified report."""
    root = directory.resolve(strict=True)
    raw = _checked_file(root, "evidence.json").read_bytes()
    data = json.loads(raw)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 2
            or type(data.get("passed")) is not bool or not isinstance(data.get("suite"), str)
            or data.get("mode") not in ("parse", "model", "prove", "controls")
            or not isinstance(data.get("cases"), list) or not isinstance(data.get("toolchain"), dict)):
        raise ValueError("Unsupported SlytherOS report")
    for key in ("sources", "artifacts"):
        if not isinstance(data.get(key), dict) or not data[key]:
            raise ValueError(f"Missing report {key}")
        for name, expected in data[key].items():
            if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                raise ValueError(f"Invalid report {key} digest: {name}")
            if key == "artifacts":
                try:
                    actual = digest(_checked_file(root, name))
                except (OSError, ValueError) as exc:
                    raise ValueError(f"Invalid report artifact: {name}") from exc
                if actual != expected:
                    raise ValueError(f"Changed report artifact: {name}")
    cases = data["cases"]
    if any(not isinstance(row, dict) or not isinstance(row.get("case"), dict)
           or not isinstance(row["case"].get("id"), str) or type(row.get("passed")) is not bool for row in cases):
        raise ValueError("Invalid retained case")
    ids = [row["case"]["id"] for row in cases]
    scoped = "scoped_selection" in data
    complete = bool(ids) and len(set(ids)) == len(ids) and "error" not in data
    requested = []
    if scoped:
        selection = data["scoped_selection"]
        requested = selection.get("requested_case_ids") if isinstance(selection, dict) else None
        complete = (complete and isinstance(requested, list) and bool(requested)
                    and all(isinstance(name, str) and name in ids for name in requested)
                    and selection.get("executed_case_ids") == ids)
    return RetainedReport(sha256(raw).hexdigest(), data["suite"], data["mode"], data["passed"], scoped,
                          complete, tuple(cases), data["sources"], data["artifacts"], data["toolchain"],
                          tuple(requested) if isinstance(requested, list) else ())


def verify_report(project: Project, directory: Path, *, python: Path) -> RetainedReport:
    """Run only the pinned project's verify-evidence command on a caller-selected report."""
    report = read_report(directory)
    _check_runner(project.root)
    if report.toolchain.get("acceptance_policy") != read_json(project.root / ACCEPTANCE):
        return replace(report, complete=False, runner_message="Unrecognized SlytherOS acceptance policy")
    # Isolated mode excludes user packages and PYTHONPATH. Only the pinned sibling
    # modules are needed by the runner. Disable bytecode writes in the checkout.
    if not python.is_absolute() or not python.is_file():
        raise ValueError("Expected the approved absolute path to SlytherOS Python 3.15")
    # Use the project's case expansion rules, including prerequisite proofs and
    # witness safety cases. Keep that coverage check independent of acceptance.
    bootstrap = """
import json, sys, types
from pathlib import Path
from hashlib import sha256
checks = json.loads(sys.argv.pop(1))
for name in ('toolchain', 'formal_toolchain', 'formal_checks'):
    path = Path('scripts') / (name + '.py')
    source = path.read_bytes()
    if sha256(source).hexdigest() != checks[str(path)]:
        raise ValueError('Changed runner input')
    runner = sys.modules[name] = types.ModuleType(name)
    runner.__file__ = str(path.resolve())
    exec(compile(source, runner.__file__, 'exec'), runner.__dict__)
report = runner.read_json(Path(sys.argv[2]) / 'evidence.json')
try:
    inventory = runner.load_inventory(runner.ROOT, report['suite'])
    selected = report.get('scoped_selection', {}).get('requested_case_ids')
    cases = runner.select_cases(inventory, report['mode'], selected)
    complete = cases == [row['case'] for row in report['cases']]
except (ValueError, KeyError, TypeError, OSError):
    complete = False
print(json.dumps(complete), flush=True)
sys.exit(runner.main())
"""
    command = [str(python), "-I", "-B", "-c", bootstrap, json.dumps(RUNNER_INPUTS),
               "verify-evidence", str(directory.resolve(strict=True))]
    run = subprocess.run(command, cwd=project.root, capture_output=True, text=True, timeout=120, check=False)
    _check_runner(project.root)
    if read_report(directory) != report:
        raise ValueError("Report changed during verification")
    coverage, _, output = run.stdout.partition("\n")
    complete = report.complete and coverage == "true"
    approved = (run.returncode == 0 and output.strip() == "Evidence matches current inputs; all selected checks completed."
                and complete and not report.scoped and report.passed
                and all(row["passed"] for row in report.cases))
    return replace(report, complete=complete, runner_exit=run.returncode,
                   runner_message=(output + run.stderr).strip(), project_approved=approved)
