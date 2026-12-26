"""Optional declarative requirement links. Project files carry no execution authority."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from tla_mcp.config import contained_path
from tla_mcp.evidence import RequirementLink


@dataclass(frozen=True)
class ProjectManifest:
    identity: str
    policy: str | None
    cases: dict[str, tuple[str, str, str | None, str | None]]
    links: list[RequirementLink]

    def for_selection(self, tool: str, target: str, configuration: str | None, proof: str | None):
        selection = (tool, target, configuration, proof)
        matches = [link for link in self.links if self.cases[link.case] == selection]
        if len(json.dumps([(link.requirement, link.case) for link in matches])) > 32768 or len(matches) > 200:
            raise ValueError("Too many project links for one selection")
        return matches


def _name(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 1024:
        raise ValueError("Invalid project identifier or selection")
    return value


def _path(value: object, suffix: str) -> str:
    name = _name(value)
    path = Path(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name or path.suffix != suffix:
        raise ValueError("Expected a workspace-relative project path")
    return name


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate project manifest key")
    return data


def load_manifest(root: Path) -> ProjectManifest:
    path = root / ".tla-mcp-project.json"
    if not path.exists() and not path.is_symlink():
        return ProjectManifest("none", None, {}, [])
    path = contained_path(path, root)
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("Expected a project manifest of at most 1 MiB")
    raw = path.read_bytes()
    data = json.loads(raw, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1
        or set(data) - {"schema_version", "requirements", "cases", "links", "policy"}
        or any(not isinstance(data.get(key), list) for key in ("requirements", "cases", "links"))
    ):
        raise ValueError("Invalid project manifest schema")
    policy = _name(data["policy"]) if "policy" in data else None
    requirements = {_name(name) for name in data["requirements"]}
    if len(requirements) != len(data["requirements"]):
        raise ValueError("Duplicate project requirement")
    cases = {}
    for case in data["cases"]:
        if not isinstance(case, dict) or set(case) - {"id", "tool", "target", "configuration", "proof"}:
            raise ValueError("Invalid project case")
        name = _name(case.get("id"))
        tool = case.get("tool")
        if (name in cases or tool not in ("sany", "tlc", "tlapm")
                or ("configuration" in case) != (tool == "tlc") or ("proof" in case and tool != "tlapm")):
            raise ValueError("Invalid or duplicate project case selection")
        cfg = _path(case["configuration"], ".cfg") if tool == "tlc" else None
        proof = _name(case["proof"]) if "proof" in case else None
        cases[name] = (tool, _path(case.get("target"), ".tla"), cfg, proof)
    links = []
    for link in data["links"]:
        if not isinstance(link, dict) or set(link) != {"requirement", "case"}:
            raise ValueError("Invalid project requirement link")
        item = RequirementLink(_name(link["requirement"]), _name(link["case"]))
        if item.requirement not in requirements or item.case not in cases:
            raise ValueError("Unknown project requirement or case")
        links.append(item)
    if len(set(links)) != len(links):
        raise ValueError("Duplicate project requirement link")
    return ProjectManifest(sha256(raw).hexdigest(), policy, cases, links)
