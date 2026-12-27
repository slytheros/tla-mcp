"""Compare imported operator bodies without using frontend or snapshot-local IDs."""

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256

from tla_mcp.domain import AnalysisBatch, Edge, EdgeKind, Symbol, SymbolKind


def _digest(value: object) -> str:
    return sha256(repr(value).encode()).hexdigest()


@dataclass(frozen=True)
class Body:
    owner: str
    # Each successive digest includes the previous evidence.
    evidence: tuple[str, ...]
    targets: tuple[str, ...]
    eligible: bool


def imported_bodies(batch: AnalysisBatch, root: str, *, pilot: bool = False) -> list[Body]:
    """Use the resolved graph, including the import closure of the declaring module."""
    symbols = {s.id: s for s in batch.symbols}
    inputs = dict(batch.input_digests)
    modules = defaultdict(list)
    imports = defaultdict(set)
    references = defaultdict(list)
    instances = {i.iid: i for i in batch.instances}
    gaps = {gap.owner_id for gap in batch.graph_gaps or ()}
    for symbol in batch.symbols:
        if symbol.kind == SymbolKind.MODULE:
            modules[symbol.name].append(symbol.id)
    for edge in batch.edges:
        if edge.kind == EdgeKind.EXTENDS_MODULE:
            imports[edge.source_id].add(edge.target_id)
        elif edge.kind == EdgeKind.REFERENCES:
            references[edge.source_id].append(edge)
    for instance in batch.instances:
        if instance.parent_id in symbols and instance.module_id in symbols:
            imports[instance.parent_id].add(instance.module_id)
        elif instance.parent_id:
            gaps.add(instance.parent_id)

    def approved(symbol: Symbol) -> bool:
        return bool(symbol.span and (symbol.span.path in inputs or symbol.span.path.startswith("jar://")))

    def declaration(symbol: Symbol) -> tuple:
        span = symbol.span
        return (symbol.kind, symbol.module, symbol.name, symbol.arity, symbol.kind_code, span,
                inputs.get(span.path) if span else None)

    declarations = {s.id: declaration(s) for s in batch.symbols}
    labels = {key: _digest(value) for key, value in declarations.items()}
    counts = Counter(declarations.values())
    closures = {}

    def closure(module: str) -> tuple[str, bool]:
        if module not in closures:
            seen = set()
            pending = list(modules[module])
            while pending:
                key = pending.pop()
                if key not in seen:
                    seen.add(key)
                    pending.extend(imports[key])
            verified = len(modules[module]) == 1 and all(
                key not in gaps and approved(symbols[key])
                and counts[declarations[key]] == 1 for key in seen
            )
            closures[module] = (_digest(sorted(labels[key] for key in seen)), verified)
        return closures[module]

    def instance_evidence(symbol: Symbol) -> tuple:
        path = symbol.instance_path or ((symbol.instance_id,) if symbol.instance_id else ())
        sites, substitutions = [], []
        for key in path:
            instance = instances.get(key)
            if instance is None:
                sites.append(None)
                continue
            sites.append((instance.name, instance.module, instance.module_name, instance.span))
            substitutions.append(tuple(
                (declarations.get(sub.formal_sid), sub.expression, sub.defaulted, sub.value_literals,
                 tuple((ref.span, declarations.get(ref.target_sid)) for ref in sub.value_refs))
                for sub in instance.substitutions
            ))
        return (declarations.get(symbol.origin_id), tuple(sites)), tuple(substitutions)

    bodies = []
    for owner in batch.symbols:
        if (owner.kind != SymbolKind.OPERATOR or not owner.span or owner.span.path == root
                or owner.span.path.startswith("jar://")):
            continue
        edges = references[owner.id]
        if pilot and (len(edges) < 8 or owner.id in gaps or owner.instance_id or owner.origin_id):
            continue
        targets = tuple(sorted({e.target_id for e in edges}, key=labels.__getitem__))
        endpoints = [owner, *(symbols[key] for key in targets)]
        imported, resolved = closure(owner.module)
        source = labels[owner.id]
        imports_key = _digest((source, imported))
        eligible = (
            batch.graph_gaps is not None and owner.id not in gaps and resolved and bool(edges)
            and all(e.span and e.span.path == owner.span.path and e.provenance == "resolved"
                    and e.detail != "substitution_value" for e in edges)
            and all(s.id not in gaps and counts[declarations[s.id]] == 1 and not s.instance_id and not s.origin_id
                    and not s.instance_path and (s.kind == SymbolKind.BUILTIN or approved(s)) for s in endpoints)
        )
        if pilot:
            # The exact ordered occurrences are included in the final key.
            # The pilot admits only ordinary, non-instantiated endpoints.
            if eligible:
                bodies.append(Body(owner.id, (imports_key, *(labels[key] for key in targets)), targets, True))
            continue
        slots = {key: slot for slot, key in enumerate(targets)}
        lexical = _digest((imports_key, tuple(labels[key] for key in targets),
                           sorted((slots[e.target_id], repr(e.span), e.detail or "") for e in edges)))
        paths, substitutes = zip(*(instance_evidence(s) for s in endpoints))
        path_key = _digest((lexical, paths))
        binding = _digest((path_key, substitutes))
        bodies.append(Body(owner.id, (source, imports_key, lexical, path_key, binding), targets, eligible))
    return bodies


@dataclass(frozen=True)
class SharedBody:
    key: str
    owner: str
    # Each target has a contiguous run of occurrences in the original order.
    groups: tuple[tuple[str, int, tuple[Edge, ...]], ...]


def shared_bodies(batch: AnalysisBatch, root: str, toolchain: str) -> Iterator[SharedBody]:
    """Intern only verified reference runs. Other edges retain their original ordinals."""
    if batch.graph_gaps is None:
        return
    runs = defaultdict(lambda: defaultdict(list))
    for ordinal, edge in enumerate(batch.edges):
        if edge.kind == EdgeKind.REFERENCES:
            runs[edge.source_id][edge.target_id].append((ordinal, edge))
    for body in imported_bodies(batch, root, pilot=True):
        groups = []
        for target in body.targets:
            run = runs[body.owner][target]
            first = run[0][0]
            if run[-1][0] - first + 1 != len(run):
                break
            groups.append((target, first, tuple(edge for _, edge in run)))
        else:
            # Equal bindings alone do not guarantee the same extraction limit,
            # role, multiplicity, token precision or application site.
            occurrences = tuple(tuple(
                (e.span, e.detail, e.span_kind, e.application_span, e.occurrence)
                for e in edges
            ) for _, _, edges in groups)
            key = _digest((toolchain, batch.analysis_version, body.evidence, occurrences))
            yield SharedBody(key, body.owner, tuple(groups))
