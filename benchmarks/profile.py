"""Measure phase costs and binding equivalence without retaining a whole generation."""

import json
from collections import Counter
from pathlib import Path

from tla_mcp.adapters.bindings import imported_bodies
from tla_mcp.adapters.sqlite_store import SQLiteStore


def profile_build(store: SQLiteStore, snapshot: str, directory: Path, milestones: dict) -> dict:
    totals = Counter()
    distinct = {key: set() for key in ("source", "imports", "lexical", "instance_path", "substitutions")}
    eligible = Counter()
    logical = Counter()
    physical = Counter()
    roots = {}
    with store.open_query(snapshot) as reader:
        modules = dict(reader.context_modules)
    for context, root in modules.items():
        stages = json.loads((directory / f"{context}.stage").read_text())
        timing = directory / f"{context}.json"
        if timing.exists():
            stages.update(json.loads(timing.read_text()))
        roots[root] = stages
        totals.update(stages)
        batch = store.read_batch(snapshot, context)
        symbols = {symbol.id: symbol for symbol in batch.symbols}
        for edge in batch.edges:
            if (edge.kind in {"references", "cites", "expands"} and edge.detail != "substitution_value"
                    and edge.span and edge.span.path != root and not edge.span.path.startswith("jar://")):
                logical[symbols[edge.target_id].kind] += 1
        for body in imported_bodies(batch, root):
            totals["imported_bodies"] += 1
            for keys, key in zip(distinct.values(), body.evidence, strict=True):
                keys.add(key)
            if body.eligible:
                eligible[body.evidence[-1]] += 1
        del batch
    with store.open_query(snapshot) as reader:
        db = reader.db
        # A shared slot always maps to the same declaration kind.
        for kind, count in db.execute("""
            WITH targets AS (
                SELECT body_key, slot, min(target_key) AS target_key
                FROM body_bindings JOIN contexts USING(context_key)
                WHERE snapshot_id=? GROUP BY body_key,slot
            )
            SELECT s.kind, count(*) FROM targets t
            JOIN body_occurrences o USING(body_key,slot)
            JOIN symbols s ON s.symbol_key=t.target_key
            WHERE o.path NOT LIKE 'jar://%' GROUP BY s.kind
        """, (snapshot,)):
            physical[kind] += count
        for kind, count in db.execute("""
            SELECT s.kind, count(*) FROM edges e JOIN contexts c USING(context_key)
            JOIN edge_terms k ON k.context_key=e.context_key AND k.term_key=e.kind
            JOIN edge_terms p ON p.context_key=e.context_key AND p.term_key=e.path
            LEFT JOIN edge_terms d ON d.context_key=e.context_key AND d.term_key=e.detail
            JOIN symbols s ON s.symbol_key=e.target_key
            WHERE c.snapshot_id=? AND k.value IN ('references','cites','expands')
              AND d.value IS NOT 'substitution_value' AND p.value<>c.root_module AND p.value NOT LIKE 'jar://%'
            GROUP BY s.kind
        """, (snapshot,)):
            physical[kind] += count
        sizes = dict(db.execute("SELECT name, sum(pgsize) FROM dbstat GROUP BY name"))
        id_bytes, symbols = db.execute("SELECT sum(length(id)), count(*) FROM symbols").fetchone()
        sources = Counter(path for path, in db.execute("SELECT path FROM context_inputs"))
        staged = sum((store.config.root / path).stat().st_size * (count - 1)
                     for path, count in sources.items() if count > 1 and not path.startswith("library://"))
    publication = directory / "publication"
    return {
        "logical_imported_references": logical, "physical_imported_references": physical,
        "symbol_id_bytes": id_bytes, "symbol_count": symbols, "repeated_workspace_source_bytes": staged,
        "sqlite_bytes": sizes, "roots": roots, "worker_totals": totals, "wall_milestones": milestones,
        "publication": json.loads(publication.read_text()) if publication.exists() else {},
        "distinct": {key: len(values) for key, values in distinct.items()},
        "eligible_bodies": sum(eligible.values()), "distinct_eligible_bodies": len(eligible),
        "repeated_eligible_bodies": sum(n for n in eligible.values() if n > 1),
    }
