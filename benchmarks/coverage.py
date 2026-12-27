"""Inspect a published suite outside the timed build and query intervals."""

from collections import Counter
from dataclasses import asdict

from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import DiagnosticCode


def audit(store: SQLiteStore, snapshot_id: str) -> dict:
    """Count emitted edges and their distinct source locations, without loading all batches."""
    with store.open_query(snapshot_id) as reader:
        roots = dict(reader.context_modules)
        contexts = {roots[key]: asdict(details) for key, details in reader.coverage_details.items()}
        diagnostics = Counter(d.code for d in reader.diagnostics(tuple(roots)))
        # Coordinates are exclusive at the end. Repeated appearances of the
        # same site through different imports count once in the distinct column.
        rows = reader.db.execute("""
            WITH logical AS (
                SELECT e.context_key, e.target_key, kind.value AS kind, precision.value AS precision,
                       path.value AS path, e.start_line, e.start_column, e.end_line, e.end_column
                FROM edges e JOIN contexts c USING(context_key)
                JOIN edge_terms kind ON kind.context_key=e.context_key AND kind.term_key=e.kind
                LEFT JOIN edge_terms detail ON detail.context_key=e.context_key AND detail.term_key=e.detail
                LEFT JOIN edge_terms precision ON precision.context_key=e.context_key AND precision.term_key=e.span_kind
                LEFT JOIN edge_terms path ON path.context_key=e.context_key AND path.term_key=e.path
                WHERE c.snapshot_id=? AND kind.value IN ('references','cites','expands')
                  AND detail.value IS NOT 'substitution_value'
                UNION ALL
                SELECT b.context_key, b.target_key, 'references', o.span_kind, o.path,
                       o.start_line, o.start_column, o.end_line, o.end_column
                FROM body_bindings b JOIN contexts c USING(context_key)
                JOIN body_occurrences o USING(body_key,slot)
                WHERE c.snapshot_id=? AND o.detail IS NOT 'substitution_value'
            )
            SELECT e.kind, COALESCE(e.precision,'missing'), target.kind,
                   CASE WHEN e.path IS NULL THEN 'unknown'
                        WHEN e.path=c.root_module THEN 'root'
                        WHEN e.path LIKE 'jar://%' THEN 'standard'
                        ELSE 'import' END AS origin,
                   count(*), count(DISTINCT e.context_key),
                   count(DISTINCT printf('%s:%d:%d:%d:%d',e.path,e.start_line,e.start_column,e.end_line,e.end_column))
                       FILTER (WHERE e.path IS NOT NULL),
                   min(printf('%s:%d:%d',e.path,e.start_line,e.start_column))
                       FILTER (WHERE e.path IS NOT NULL)
            FROM logical e JOIN contexts c USING(context_key)
            JOIN symbols target ON target.symbol_key=e.target_key
            GROUP BY 1,2,3,4 ORDER BY 1,2,3,4
        """, (snapshot_id, snapshot_id))
        groups = [
            {"kind": kind, "precision": precision, "target_kind": target, "origin": origin,
             "edges": count, "contexts": count_contexts, "distinct_sites": sites, "example": example}
            for kind, precision, target, origin, count, count_contexts, sites, example in rows
        ]
        return {
            "contexts": contexts, "groups": groups, "diagnostics": diagnostics,
            "dropped_reference_diagnostics": diagnostics[DiagnosticCode.BODY_REFERENCES_DROPPED],
            "unresolved_reference_diagnostics": diagnostics[DiagnosticCode.UNRESOLVED_REFERENCE],
        }
