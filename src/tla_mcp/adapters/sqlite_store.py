"""Persistent, generation-scoped SQLite storage for the semantic index."""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import fields
from functools import partial
from heapq import merge
from pathlib import Path
from typing import Self

from tla_mcp.adapters.bindings import SharedBody, shared_bodies
from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    CoverageDetails,
    CoverageGap,
    Diagnostic,
    Edge,
    EdgeKind,
    ModuleInstance,
    ProofOutline,
    Provenance,
    ResolutionContext,
    Snapshot,
    SourceSpan,
    Symbol,
    WorkspaceConfig,
    combined_coverage,
)
from tla_mcp.index import PENDING_VERSION, CacheEntry, SourceChanged, publication_rank
from tla_mcp.workspace import capture_workspace, discover, workspace_identity

# Keep the existing file so upgrading a workspace preserves its history.
_FILE_VERSION = 2
_SCHEMA_VERSION = 3
_EDGE_INDEXES = {"edges_source": "source_key", "edges_target": "target_key"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL,
    toolchain_digest TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    completeness TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS index_head (
    workspace_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id)
);
CREATE TABLE IF NOT EXISTS files (
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, path)
);
"""
# The private staging database uses the same row layout. Only publication
# needs secondary indexes, full-text indexing and foreign-key validation.
_GRAPH_SCHEMA = """
CREATE TABLE IF NOT EXISTS contexts (
    context_key INTEGER PRIMARY KEY,
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    context_id TEXT NOT NULL,
    root_module TEXT NOT NULL,
    library_paths TEXT NOT NULL,
    completeness TEXT NOT NULL,
    batch BLOB NOT NULL,
    UNIQUE (snapshot_id, context_id)
);
CREATE TABLE IF NOT EXISTS pending_contexts (
    context_key INTEGER PRIMARY KEY REFERENCES contexts ON DELETE CASCADE,
    previous_snapshot_id TEXT REFERENCES snapshots(id)
);
CREATE TABLE IF NOT EXISTS context_resolution (
    context_key INTEGER PRIMARY KEY REFERENCES contexts ON DELETE CASCADE,
    bundled_modules TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_inputs (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    path TEXT NOT NULL,
    PRIMARY KEY (context_key, path)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS context_analysis (
    context_key INTEGER PRIMARY KEY REFERENCES contexts ON DELETE CASCADE,
    version INTEGER NOT NULL,
    coverage TEXT
);
CREATE TABLE IF NOT EXISTS graph_evidence (
    context_key INTEGER PRIMARY KEY REFERENCES contexts ON DELETE CASCADE,
    gaps TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS texts (
    text_key INTEGER PRIMARY KEY,
    value TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS symbols (
    symbol_key INTEGER PRIMARY KEY,
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    module TEXT NOT NULL,
    path TEXT,
    statement_key INTEGER REFERENCES texts,
    comments_key INTEGER REFERENCES texts,
    payload TEXT NOT NULL,
    UNIQUE (context_key, id),
    UNIQUE (context_key, symbol_key)
);
CREATE TABLE IF NOT EXISTS edge_terms (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    term_key INTEGER NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (context_key, term_key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS edges (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    source_key INTEGER NOT NULL,
    target_key INTEGER NOT NULL,
    kind INTEGER NOT NULL,
    provenance INTEGER NOT NULL,
    detail INTEGER,
    span_kind INTEGER,
    path INTEGER,
    start_line INTEGER,
    start_column INTEGER,
    end_line INTEGER,
    end_column INTEGER,
    PRIMARY KEY (context_key, ordinal),
    FOREIGN KEY (context_key, source_key) REFERENCES symbols(context_key, symbol_key),
    FOREIGN KEY (context_key, target_key) REFERENCES symbols(context_key, symbol_key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS edge_sites (
    context_key INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    occurrence INTEGER,
    start_line INTEGER,
    start_column INTEGER,
    end_line INTEGER,
    end_column INTEGER,
    PRIMARY KEY (context_key, ordinal),
    FOREIGN KEY (context_key, ordinal) REFERENCES edges(context_key, ordinal) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS shared_bodies (
    body_key INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS body_occurrences (
    body_key INTEGER NOT NULL REFERENCES shared_bodies ON DELETE CASCADE,
    slot INTEGER NOT NULL,
    position INTEGER NOT NULL,
    detail TEXT,
    span_kind TEXT,
    path TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    start_column INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    end_column INTEGER NOT NULL,
    occurrence INTEGER,
    app_start_line INTEGER,
    app_start_column INTEGER,
    app_end_line INTEGER,
    app_end_column INTEGER,
    PRIMARY KEY (body_key, slot, position)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS body_bindings (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    source_key INTEGER NOT NULL,
    target_key INTEGER NOT NULL,
    body_key INTEGER NOT NULL REFERENCES shared_bodies,
    slot INTEGER NOT NULL,
    first_ordinal INTEGER NOT NULL,
    PRIMARY KEY (context_key, first_ordinal),
    FOREIGN KEY (context_key, source_key) REFERENCES symbols(context_key, symbol_key),
    FOREIGN KEY (context_key, target_key) REFERENCES symbols(context_key, symbol_key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS instances (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (context_key, ordinal)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS diagnostics (
    context_key INTEGER NOT NULL REFERENCES contexts ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (context_key, ordinal)
) WITHOUT ROWID;
"""
_SEARCH_SCHEMA = """
CREATE INDEX IF NOT EXISTS bindings_source ON body_bindings(context_key, source_key);
CREATE INDEX IF NOT EXISTS bindings_target ON body_bindings(context_key, target_key);
CREATE INDEX IF NOT EXISTS bindings_body ON body_bindings(body_key);
CREATE INDEX IF NOT EXISTS contexts_root ON contexts(snapshot_id, root_module);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(context_key, name);
CREATE INDEX IF NOT EXISTS symbols_qualified ON symbols(context_key, qualified_name);
CREATE INDEX IF NOT EXISTS symbols_module ON symbols(context_key, module, path);
CREATE VIEW IF NOT EXISTS symbol_data AS
    SELECT s.*, c.snapshot_id, c.context_id, st.value AS statement, ct.value AS comments
    FROM symbols s JOIN contexts c USING(context_key)
    LEFT JOIN texts st ON st.text_key=s.statement_key
    LEFT JOIN texts ct ON ct.text_key=s.comments_key;
CREATE VIRTUAL TABLE IF NOT EXISTS symbol_fts USING fts5(
    name, statement, comments, content='symbol_data', content_rowid='symbol_key'
);
"""

def _create_tables(db: sqlite3.Connection, schema: str) -> None:
    for statement in schema.split(";"):
        if statement.strip():
            db.execute(statement)


def _create_edge_indexes(db: sqlite3.Connection) -> None:
    for name, column in _EDGE_INDEXES.items():
        db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON edges(context_key, {column})")


def _fields(item):
    # Avoid recursively deep-copying the entire graph before serializing it.
    return {field.name: getattr(item, field.name) for field in fields(item)}


def _encode(item) -> str:
    return json.dumps(item, default=_fields, separators=(",", ":"))


def _symbol_payload(symbol: Symbol) -> str:
    return _encode({
        "uid": symbol.uid, "arity": symbol.arity, "level": symbol.level, "span": symbol.span,
        "kind_code": symbol.kind_code, "instance_id": symbol.instance_id, "visibility": symbol.visibility,
        "origin_id": symbol.origin_id,
        "instance_path": symbol.instance_path,
    })


_SYMBOL_COLUMNS = "id, kind, name, module, context_id, statement, comments, payload"


def _decode_symbol(row: tuple) -> Symbol:
    identity, kind, name, module, context, statement, comments, payload = row
    data = json.loads(payload)
    data.update(sid=identity, kind=kind, name=name, module=module, context_id=context,
                statement=statement, comments=comments)
    return Symbol.from_dict(data)


def _graph_gaps(db: sqlite3.Connection, key: int) -> tuple[CoverageGap, ...] | None:
    row = db.execute("SELECT gaps FROM graph_evidence WHERE context_key=?", (key,)).fetchone()
    return tuple(CoverageGap.from_dict(gap) for gap in json.loads(row[0])) if row else None


def _write_bodies(db: sqlite3.Connection, context_key: int, ids: dict[str, int],
                  bodies: tuple[SharedBody, ...]) -> set[int]:
    shared = set()
    for body in bodies:
        cursor = db.execute("INSERT OR IGNORE INTO shared_bodies(fingerprint) VALUES (?)", (body.key,))
        key = cursor.lastrowid if cursor.rowcount else db.execute(
            "SELECT body_key FROM shared_bodies WHERE fingerprint=?", (body.key,)
        ).fetchone()[0]
        db.executemany("INSERT INTO body_bindings VALUES (?,?,?,?,?,?)", (
            (context_key, ids[body.owner], ids[target], key, slot, first)
            for slot, (target, first, _) in enumerate(body.groups)
        ))
        for slot, (_, first, edges) in enumerate(body.groups):
            shared.update(range(first, first + len(edges)))
            if cursor.rowcount:
                db.executemany("INSERT INTO body_occurrences VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (_occurrence_row(key, slot, pos, edge) for pos, edge in enumerate(edges)))
    return shared


def _occurrence_row(key: int, slot: int, position: int, edge: Edge) -> tuple:
    span = edge.span
    app = edge.application_span
    if not span or (app and app.path != span.path):
        raise ValueError("Application and token must share a source file")
    coords = (app.start_line, app.start_column, app.end_line, app.end_column) if app else (None,) * 4
    return (key, slot, position, edge.detail, edge.span_kind, span.path, span.start_line,
            span.start_column, span.end_line, span.end_column, edge.occurrence, *coords)


def _write_edges(db: sqlite3.Connection, context_key: int, ids: dict[str, int], edges: tuple[Edge, ...],
                 bodies: tuple[SharedBody, ...]) -> None:
    shared = _write_bodies(db, context_key, ids, bodies)
    # The dictionary belongs to this context, so stage keys survive publication unchanged.
    terms: dict[str, int] = {}

    def intern(value: str | None) -> int | None:
        return None if value is None else terms.setdefault(value, len(terms) + 1)

    def rows():
        for ordinal, edge in enumerate(edges):
            if ordinal in shared:
                continue
            span = edge.span
            location = (None, None, None, None, None)
            if span is not None:
                location = (intern(span.path), span.start_line, span.start_column, span.end_line, span.end_column)
            yield (context_key, ordinal, ids[edge.source_id], ids[edge.target_id],
                   intern(edge.kind), intern(edge.provenance), intern(edge.detail), intern(edge.span_kind), *location)

    db.executemany("INSERT INTO edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows())

    def sites():
        for ordinal, edge in enumerate(edges):
            if ordinal in shared:
                continue
            span = edge.application_span
            if span and (not edge.span or span.path != edge.span.path):
                raise ValueError("Application and token must share a source file")
            if span or edge.occurrence is not None:
                coords = (span.start_line, span.start_column, span.end_line, span.end_column) if span else (None,) * 4
                yield context_key, ordinal, edge.occurrence, *coords

    db.executemany("INSERT INTO edge_sites VALUES (?,?,?,?,?,?,?)", sites())
    db.executemany("INSERT INTO edge_terms VALUES (?,?,?)",
                   ((context_key, key, value) for value, key in terms.items()))


def _edge_terms(db: sqlite3.Connection, context_key: int) -> dict[int, str]:
    return dict(db.execute("SELECT term_key, value FROM edge_terms WHERE context_key=?", (context_key,)))


def _read_edges(db: sqlite3.Connection, context_key: int, terms: dict[int, str], *,
                endpoint: str | None = None, symbol_id: str | None = None) -> Iterator[Edge]:
    where = ""
    params = (context_key,)
    if endpoint:
        # Force the adjacency index even when the ordinal order makes a scan look cheap.
        where = f"""AND e.{endpoint}_key=(SELECT symbol_key FROM symbols WHERE context_key=? AND id=?)"""
        params += (context_key, symbol_id)
    index = f"INDEXED BY edges_{endpoint}" if endpoint else ""
    rows = db.execute(f"""
        SELECT e.ordinal, source.id, target.id, e.kind, e.provenance, e.detail, e.span_kind, e.path,
               e.start_line, e.start_column, e.end_line, e.end_column,
               site.occurrence, site.start_line, site.start_column, site.end_line, site.end_column
        FROM edges e {index}
        LEFT JOIN edge_sites site USING(context_key,ordinal)
        JOIN symbols source ON source.symbol_key=e.source_key
        JOIN symbols target ON target.symbol_key=e.target_key
        WHERE e.context_key=? {where} ORDER BY e.ordinal""", params)
    shared_index = f"INDEXED BY bindings_{endpoint}" if endpoint else ""
    shared = db.execute(f"""
        SELECT e.first_ordinal + o.position, source.id, target.id, o.detail, o.span_kind, o.path,
               o.start_line, o.start_column, o.end_line, o.end_column, o.occurrence,
               o.app_start_line, o.app_start_column, o.app_end_line, o.app_end_column
        FROM body_bindings e {shared_index}
        JOIN body_occurrences o USING(body_key,slot)
        JOIN symbols source ON source.symbol_key=e.source_key
        JOIN symbols target ON target.symbol_key=e.target_key
        WHERE e.context_key=? {where} ORDER BY e.first_ordinal, o.position""", params)

    def ordinary():
        for ordinal, src, dst, kind, provenance, detail, precision, path, *coords in rows:
            yield ordinal, src, dst, EdgeKind(terms[kind]), Provenance(terms[provenance]), (
                terms[detail] if detail is not None else None), (
                terms[precision] if precision is not None else None), (
                terms[path] if path is not None else None), *coords

    def imported():
        for ordinal, src, dst, *data in shared:
            yield ordinal, src, dst, EdgeKind.REFERENCES, Provenance.RESOLVED, *data

    for _, src, dst, kind, provenance, detail, precision, path, lb, cb, le, ce, occurrence, al, ac, bl, bc in merge(
        ordinary(), imported(), key=lambda row: row[0]
    ):
        span = SourceSpan(path, lb, cb, le, ce) if path is not None else None
        yield Edge(src, dst, kind, provenance, span, detail, precision,
                   SourceSpan(path, al, ac, bl, bc) if al is not None else None, occurrence)


class SQLiteStore:
    """Store one approved workspace configuration in its designated state directory."""

    def __init__(self, workspace: WorkspaceConfig):
        config = validate_config(workspace)
        self.profile_dir: Path | None = None
        self.config = config
        self.workspace_id, self.config_digest = workspace_identity(config)
        self.state_dir = config.state_dir
        self.path = self.state_dir / f"index-v{_FILE_VERSION}-{self.workspace_id}.sqlite3"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        for suffix in ("", "-wal", "-shm", "-journal"):
            contained_path(Path(str(self.path) + suffix), self.state_dir, strict=False)
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY)")
                versions = db.execute("SELECT version FROM schema_version").fetchall()
                if versions and versions not in ([(2,)], [(_SCHEMA_VERSION,)]):
                    raise ValueError(f"Unsupported index schema version: {versions}")
                # A v2 reader would silently omit shared edges. Mark the upgrade
                # in the same transaction that installs the new tables.
                if versions != [(_SCHEMA_VERSION,)]:
                    db.execute("DELETE FROM schema_version")
                    db.execute("INSERT INTO schema_version VALUES (?)", (_SCHEMA_VERSION,))
                _create_tables(db, _SCHEMA)
                _create_tables(db, _GRAPH_SCHEMA)
                _create_tables(db, _SEARCH_SCHEMA)
                _create_edge_indexes(db)
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def _open_snapshot(
        self, db: sqlite3.Connection, workspace_id: str, snapshot_id: str | None,
    ) -> Snapshot:
        if workspace_id != self.workspace_id:
            raise KeyError(workspace_id)
        if snapshot_id is None:
            head = db.execute("SELECT snapshot_id FROM index_head WHERE workspace_id=?", (workspace_id,)).fetchone()
            if head is None:
                raise KeyError(workspace_id)
            snapshot_id = head[0]
        row = db.execute(
            "SELECT toolchain_digest, config_digest, completeness FROM snapshots WHERE id=? AND workspace_id=?",
            (snapshot_id, workspace_id),
        ).fetchone()
        if row is None:
            raise KeyError(snapshot_id)
        files = db.execute("SELECT path, digest FROM files WHERE snapshot_id=? ORDER BY path", (snapshot_id,))
        return Snapshot(snapshot_id, workspace_id, tuple(files), row[0], row[1], Completeness(row[2]))

    def open_snapshot(self, workspace_id: str, snapshot_id: str | None = None) -> Snapshot:
        with self._connect() as db:
            db.execute("BEGIN")
            return self._open_snapshot(db, workspace_id, snapshot_id)

    @staticmethod
    def _decode_batch(db: sqlite3.Connection, row: tuple) -> AnalysisBatch:
        key, snapshot_id, context_id, completeness, payload = row
        metadata = json.loads(zlib.decompress(payload))
        analysis = db.execute("SELECT version, coverage FROM context_analysis WHERE context_key=?", (key,)).fetchone()
        version, details = analysis or (0, None)
        resolution = db.execute("SELECT bundled_modules FROM context_resolution WHERE context_key=?", (key,)).fetchone()
        symbols = db.execute(f"SELECT {_SYMBOL_COLUMNS} FROM symbol_data WHERE context_key=? ORDER BY symbol_key",
                             (key,))
        instances = db.execute("SELECT payload FROM instances WHERE context_key=? ORDER BY ordinal", (key,))
        diagnostics = db.execute("SELECT payload FROM diagnostics WHERE context_key=? ORDER BY ordinal", (key,))
        return AnalysisBatch(
            context_id=context_id, snapshot_id=snapshot_id, completeness=Completeness(completeness),
            analysis_version=version,
            bundled_modules=tuple(json.loads(resolution[0])) if resolution else None,
            graph_gaps=_graph_gaps(db, key),
            coverage_details=CoverageDetails.from_dict(json.loads(details)) if details else None,
            input_digests=tuple(tuple(item) for item in metadata["input_digests"]),
            proofs=tuple(ProofOutline.from_dict(proof) for proof in metadata["proofs"]),
            symbols=tuple(map(_decode_symbol, symbols)), edges=tuple(_read_edges(db, key, _edge_terms(db, key))),
            instances=tuple(ModuleInstance.from_dict(json.loads(value)) for value, in instances),
            diagnostics=tuple(Diagnostic.from_dict(json.loads(value)) for value, in diagnostics),
        )

    @staticmethod
    def _read_batches(db: sqlite3.Connection, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        rows = db.execute("""SELECT context_key,snapshot_id,context_id,completeness,batch
                             FROM contexts WHERE snapshot_id=? ORDER BY context_id""", (snapshot_id,))
        return tuple(SQLiteStore._decode_batch(db, row) for row in rows)

    def read_batches(self, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM snapshots WHERE id=?", (snapshot_id,)).fetchone() is None:
                raise KeyError(snapshot_id)
            return self._read_batches(db, snapshot_id)

    def has_pending(self, snapshot_id: str) -> bool:
        with self._connect() as db:
            return db.execute("""SELECT 1 FROM pending_contexts JOIN contexts USING(context_key)
                                 WHERE snapshot_id=? LIMIT 1""", (snapshot_id,)).fetchone() is not None

    def read_cache(self, workspace_id: str, snapshot_id: str | None = None) -> tuple[Snapshot, dict[str, CacheEntry]]:
        """Read only closure metadata to decide reuse, without loading all graph payloads."""
        with self._connect() as db:
            db.execute("BEGIN")
            snapshot = self._open_snapshot(db, workspace_id, snapshot_id)
            inputs = {key: [] for key, in db.execute(
                "SELECT context_id FROM contexts WHERE snapshot_id=?", (snapshot.id,))}
            for key, path, digest in db.execute(
                """SELECT c.context_id, i.path, f.digest FROM contexts c
                   LEFT JOIN pending_contexts p USING(context_key)
                   JOIN contexts source ON source.context_id=c.context_id
                     AND source.snapshot_id=COALESCE(p.previous_snapshot_id,c.snapshot_id)
                   JOIN context_inputs i ON i.context_key=source.context_key
                   JOIN files f ON f.snapshot_id=source.snapshot_id AND f.path=i.path
                   WHERE c.snapshot_id=? ORDER BY c.context_id, i.path""", (snapshot.id,),
            ):
                inputs[key].append((path, digest))
            entries = {
                key: CacheEntry(Completeness(value), tuple(inputs[key]), version, root,
                                tuple(json.loads(bundled)) if bundled is not None else None)
                for key, value, version, root, bundled in db.execute(
                    """SELECT context_id, completeness, COALESCE(version,0), root_module, bundled_modules
                       FROM contexts LEFT JOIN context_analysis USING(context_key)
                       LEFT JOIN context_resolution USING(context_key) WHERE snapshot_id=?""", (snapshot.id,))
            }
            return snapshot, entries

    def read_batch(self, snapshot_id: str, context_id: str) -> AnalysisBatch:
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT context_key,snapshot_id,context_id,completeness,batch FROM contexts WHERE snapshot_id=? AND context_id=?",
                             (snapshot_id, context_id)).fetchone()
            if row is None:
                raise KeyError((snapshot_id, context_id))
            return self._decode_batch(db, row)

    def read_generation(
        self, workspace_id: str, snapshot_id: str | None = None,
    ) -> tuple[Snapshot, tuple[AnalysisBatch, ...]]:
        """Read coverage and graph from the same transaction, including during retries."""
        with self._connect() as db:
            db.execute("BEGIN")
            snapshot = self._open_snapshot(db, workspace_id, snapshot_id)
            return snapshot, self._read_batches(db, snapshot.id)

    @contextmanager
    def open_query(self, snapshot_id: str) -> Iterator[SQLiteQueryReader]:
        """Pin query metadata, symbols and edges to the same read transaction."""
        with self._connect() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM snapshots WHERE id=? AND workspace_id=?",
                          (snapshot_id, self.workspace_id)).fetchone() is None:
                raise KeyError(snapshot_id)
            yield SQLiteQueryReader(db, snapshot_id)

    def advance_head(self, snapshot: Snapshot) -> None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._open_snapshot(db, snapshot.workspace_id, snapshot.id)
            self._publish_head(db, snapshot)
            db.commit()

    def _publish_head(self, db: sqlite3.Connection, snapshot: Snapshot) -> None:
        if capture_workspace(self.config)[1] != snapshot:
            raise SourceChanged("Source snapshot changed during analysis")
        db.execute(
            """INSERT INTO index_head VALUES (?, ?)
               ON CONFLICT(workspace_id) DO UPDATE SET snapshot_id=excluded.snapshot_id""",
            (snapshot.workspace_id, snapshot.id),
        )

    def open_publication(
        self, snapshot: Snapshot, contexts: tuple[ResolutionContext, ...] = (),
    ) -> SnapshotPublication:
        """Open a staged publication that streams batches to disk before one atomic publish."""
        return SnapshotPublication(self, snapshot, contexts or discover(self.config))

    def replace_snapshot(
        self, snapshot: Snapshot, batches: tuple[AnalysisBatch, ...], *,
        contexts: tuple[ResolutionContext, ...] = (), validate: Callable[[], None] | None = None,
    ) -> None:
        """Publish every context together, retaining all other snapshot generations."""
        if snapshot.workspace_id != self.workspace_id or snapshot.config_digest != self.config_digest:
            raise ValueError("Snapshot belongs to a different workspace configuration")
        with self.open_publication(snapshot, contexts) as publication:
            for batch in batches:
                context = publication.contexts.get(batch.context_id)
                if context is None:
                    raise ValueError("Missing or unexpected context batches")
                publication.stage(context, batch)
            publication.publish(validate=validate)

    @staticmethod
    def _insert_batch(db: sqlite3.Connection, batch: AnalysisBatch, context: ResolutionContext,
                      bodies: tuple[SharedBody, ...]) -> None:
        metadata = {"input_digests": batch.input_digests, "proofs": batch.proofs}
        cursor = db.execute(
            """INSERT INTO contexts(snapshot_id,context_id,root_module,library_paths,completeness,batch)
               VALUES (?,?,?,?,?,?)""",
            (batch.snapshot_id, batch.context_id, context.root_module,
             _encode([str(path) for path in context.ordered_library_paths]), batch.completeness,
             zlib.compress(_encode(metadata).encode(), level=1)),
        )
        key = cursor.lastrowid
        db.execute("INSERT INTO context_analysis VALUES (?,?,?)", (
            key, batch.analysis_version, _encode(batch.coverage_details) if batch.coverage_details else None))
        if batch.bundled_modules is not None:
            db.execute("INSERT INTO context_resolution VALUES (?,?)", (key, _encode(batch.bundled_modules)))
        if batch.graph_gaps is not None:
            db.execute("INSERT INTO graph_evidence VALUES (?,?)", (key, _encode(batch.graph_gaps)))
        db.executemany("INSERT INTO context_inputs VALUES (?,?)", ((key, path) for path, _ in batch.input_digests))
        db.executemany("INSERT INTO instances VALUES (?,?,?)",
                       ((key, i, _encode(instance)) for i, instance in enumerate(batch.instances)))
        db.executemany("INSERT INTO diagnostics VALUES (?,?,?)",
                       ((key, i, _encode(d)) for i, d in enumerate(batch.diagnostics)))

        texts = {text for s in batch.symbols for text in (s.statement, s.comments) if text is not None}
        db.executemany("INSERT OR IGNORE INTO texts(value) VALUES (?)", ((text,) for text in texts))
        text_keys = {text: db.execute("SELECT text_key FROM texts WHERE value=?", (text,)).fetchone()[0]
                     for text in texts}
        # Workers hold the staging write lock while assigning the next contiguous range.
        base = db.execute("SELECT COALESCE(MAX(symbol_key),0) FROM symbols").fetchone()[0]
        ids = {s.id: i for i, s in enumerate(batch.symbols, base + 1)}
        db.executemany("INSERT INTO symbols VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
            (ids[s.id], key, s.id, s.kind, s.name, s.qualified_name, s.module, s.span.path if s.span else None,
             text_keys.get(s.statement), text_keys.get(s.comments), _symbol_payload(s))
            for s in batch.symbols
        ))
        _write_edges(db, key, ids, batch.edges, bodies)


def _publish_bodies(db: sqlite3.Connection, context_offset: int, symbol_offset: int) -> None:
    # Only winning contexts can add bindings. Keep the body itself if an
    # earlier snapshot already owns it, even when that snapshot is no longer head.
    db.execute("""CREATE TEMP TABLE body_map AS
                  SELECT DISTINCT b.body_key AS old_key, b.fingerprint, m.body_key AS existing
                  FROM stage.body_bindings JOIN winners USING(context_key)
                  JOIN stage.shared_bodies b USING(body_key)
                  LEFT JOIN main.shared_bodies m ON m.fingerprint=b.fingerprint""")
    db.execute("CREATE UNIQUE INDEX body_map_key ON body_map(old_key)")
    db.execute("INSERT INTO shared_bodies(fingerprint) SELECT fingerprint FROM body_map WHERE existing IS NULL")
    db.execute("""INSERT INTO body_occurrences
                  SELECT m.body_key, o.slot, o.position, o.detail, o.span_kind, o.path, o.start_line,
                         o.start_column, o.end_line, o.end_column, o.occurrence,
                         o.app_start_line, o.app_start_column, o.app_end_line, o.app_end_column
                  FROM body_map b JOIN main.shared_bodies m USING(fingerprint)
                  JOIN stage.body_occurrences o ON o.body_key=b.old_key WHERE b.existing IS NULL""")
    db.execute("""INSERT INTO body_bindings
                  SELECT context_key+?,source_key+?,target_key+?,m.body_key,slot,first_ordinal
                  FROM stage.body_bindings e JOIN winners USING(context_key)
                  JOIN body_map b ON b.old_key=e.body_key JOIN main.shared_bodies m USING(fingerprint)""",
               (context_offset, symbol_offset, symbol_offset))


def _publish_rows(db: sqlite3.Connection, snapshot_id: str, winners: set[str], *, replacing: bool) -> float:
    """Copy winning contexts using integer offsets for their private staging keys."""
    db.execute("CREATE TEMP TABLE winners(context_key INTEGER PRIMARY KEY, context_id TEXT UNIQUE)")
    db.executemany("INSERT INTO winners SELECT context_key, context_id FROM stage.contexts WHERE context_id=?",
                   ((key,) for key in winners))
    if replacing:
        # Remove old FTS postings before the context cascade removes their source text.
        db.execute("""INSERT INTO symbol_fts(symbol_fts,rowid,name,statement,comments)
                      SELECT 'delete',symbol_key,name,statement,comments FROM symbol_data
                      WHERE snapshot_id=? AND context_id IN (SELECT context_id FROM winners)""", (snapshot_id,))
        db.execute("""DELETE FROM contexts WHERE snapshot_id=? AND context_id IN (SELECT context_id FROM winners)""",
                   (snapshot_id,))
    context_offset = db.execute("SELECT COALESCE(MAX(context_key),0) FROM contexts").fetchone()[0]
    symbol_offset = db.execute("SELECT COALESCE(MAX(symbol_key),0) FROM symbols").fetchone()[0]
    db.execute("""INSERT INTO contexts
                  SELECT context_key+?,snapshot_id,context_id,root_module,library_paths,completeness,batch
                  FROM stage.contexts JOIN winners USING(context_key,context_id)""", (context_offset,))
    for table, columns in (("context_inputs", "path"), ("context_analysis", "version,coverage"),
                           ("graph_evidence", "gaps"), ("context_resolution", "bundled_modules"),
                           ("instances", "ordinal,payload"),
                           ("diagnostics", "ordinal,payload"), ("edge_terms", "term_key,value")):
        db.execute(f"""INSERT INTO main.{table} SELECT context_key+?,{columns}
                       FROM stage.{table} JOIN winners USING(context_key)""", (context_offset,))

    # Text keys are shared across generations, so map by value instead of offset.
    db.execute("""INSERT OR IGNORE INTO texts(value) SELECT value FROM stage.texts
                  WHERE text_key IN (SELECT statement_key FROM stage.symbols JOIN winners USING(context_key)
                                     UNION SELECT comments_key FROM stage.symbols JOIN winners USING(context_key))""")
    db.execute("CREATE TEMP TABLE text_map (old_key INTEGER PRIMARY KEY, new_key INTEGER NOT NULL)")
    db.execute("""INSERT INTO text_map SELECT s.text_key, t.text_key FROM stage.texts s
                  JOIN main.texts t USING(value)""")
    db.execute("""INSERT INTO symbols
                  SELECT symbol_key+?,context_key+?,id,kind,name,qualified_name,module,path,
                         st.new_key,ct.new_key,payload
                  FROM stage.symbols JOIN winners USING(context_key)
                  LEFT JOIN text_map st ON st.old_key=statement_key
                  LEFT JOIN text_map ct ON ct.old_key=comments_key""", (symbol_offset, context_offset))
    db.execute("""INSERT INTO symbol_fts(rowid,name,statement,comments)
                  SELECT symbol_key,name,statement,comments FROM symbol_data WHERE symbol_key>?""", (symbol_offset,))

    _publish_bodies(db, context_offset, symbol_offset)
    bulk = (db.execute("SELECT 1 FROM edges LIMIT 1").fetchone() is None
            and db.execute("SELECT 1 FROM stage.edges LIMIT 1").fetchone() is not None)
    if bulk:
        for name in _EDGE_INDEXES:
            db.execute(f"DROP INDEX main.{name}")
    db.execute("""INSERT INTO edges
                  SELECT context_key+?,ordinal,source_key+?,target_key+?,kind,provenance,detail,span_kind,path,
                         start_line,start_column,end_line,end_column
                  FROM stage.edges JOIN winners USING(context_key)""", (context_offset, symbol_offset, symbol_offset))
    db.execute("""INSERT INTO edge_sites
                  SELECT context_key+?,ordinal,occurrence,start_line,start_column,end_line,end_column
                  FROM stage.edge_sites JOIN winners USING(context_key)""", (context_offset,))
    indexing = time.monotonic()
    if bulk:
        _create_edge_indexes(db)
    index_seconds = time.monotonic() - indexing
    if replacing:
        db.execute("DELETE FROM shared_bodies WHERE body_key NOT IN (SELECT body_key FROM body_bindings)")
        # A retry may replace the last reference to a text. Historical snapshots
        # and contexts that won the coverage comparison still own their text.
        db.execute("""DELETE FROM texts WHERE text_key NOT IN (
                      SELECT statement_key FROM symbols WHERE statement_key IS NOT NULL
                      UNION SELECT comments_key FROM symbols WHERE comments_key IS NOT NULL)""")
    return index_seconds


def _stage(path: Path, snapshot: Snapshot, contexts: dict, context: ResolutionContext, batch: AnalysisBatch,
           *, profile_dir: Path | None = None) -> None:
    started = time.monotonic()
    if context != contexts.get(context.id) or batch.context_id != context.id or batch.snapshot_id != snapshot.id:
        raise ValueError("Analyzer returned a batch for a different context or snapshot")
    if any(diagnostic.code == "snapshot_mismatch" for diagnostic in batch.diagnostics):
        raise SourceChanged("Source snapshot changed during analysis")
    manifest = dict(snapshot.source_digests)
    if any(manifest.get(name) != digest for name, digest in batch.input_digests):
        raise ValueError("Batch input is missing from or differs from the captured manifest")
    if (batch.symbols or batch.completeness == Completeness.COMPLETE) and context.root_module not in dict(
        batch.input_digests
    ):
        raise ValueError("Batch input closure is missing its root module")
    ids = {symbol.id for symbol in batch.symbols}
    if len(ids) != len(batch.symbols):
        raise ValueError("Duplicate semantic identity within context")
    if any(symbol.context_id != batch.context_id for symbol in batch.symbols):
        raise ValueError("Symbol belongs to a different context")
    if any(edge.source_id not in ids or edge.target_id not in ids for edge in batch.edges):
        raise ValueError("Semantic edge has a missing endpoint")
    if any(s.origin_id is not None and s.origin_id not in ids for s in batch.symbols):
        raise ValueError("Symbol origin is absent from its context")
    if any(site not in ids for symbol in batch.symbols for site in symbol.instance_path):
        raise ValueError("Instance path is absent from its context")
    if any(endpoint is not None and endpoint not in ids for gap in batch.graph_gaps or ()
           for endpoint in (gap.owner_id, gap.target_id)):
        raise ValueError("Coverage evidence has a missing endpoint")
    # Compute binding evidence outside the serial staging write lock.
    matching = time.monotonic()
    bodies = tuple(shared_bodies(batch, context.root_module, snapshot.toolchain_digest))
    waiting = time.monotonic()
    # Each worker has its own connection. A failed write aborts the entire private publication.
    with closing(sqlite3.connect(path, timeout=300)) as db:
        # The stage has no snapshots table. The main transaction validates all foreign keys.
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM contexts WHERE context_id=?", (context.id,)).fetchone():
            raise ValueError("Duplicate context batches")
        acquired = time.monotonic()
        SQLiteStore._insert_batch(db, batch, context, bodies)
        db.commit()
    if profile_dir is not None:
        (profile_dir / f"{context.id}.stage").write_text(_encode({
            "stage_validation": matching - started,
            "binding_comparison": waiting - matching,
            "stage_wait": acquired - waiting,
            "shared_operators": len(bodies),
            "stage_write": time.monotonic() - acquired,
        }))


class SnapshotPublication:
    """Stage batches in a disposable database and publish one validated generation."""

    def __init__(self, store: SQLiteStore, snapshot: Snapshot, contexts: tuple[ResolutionContext, ...]):
        if snapshot.workspace_id != store.workspace_id or snapshot.config_digest != store.config_digest:
            raise ValueError("Snapshot belongs to a different workspace configuration")
        self.store = store
        self.snapshot = snapshot
        self.contexts = {context.id: context for context in contexts}
        self._directory = tempfile.TemporaryDirectory(prefix="stage-", dir=store.state_dir)
        self.path = Path(self._directory.name) / "stage.sqlite3"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA journal_mode=OFF")
            _create_tables(db, _GRAPH_SCHEMA)
        self.stage = partial(_stage, self.path, snapshot, self.contexts, profile_dir=store.profile_dir)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self._directory.cleanup()

    def publish(self, *, validate: Callable[[], None] | None = None) -> None:
        started = time.monotonic()
        snapshot = self.snapshot
        with self.store._connect() as db:
            db.execute("ATTACH DATABASE ? AS stage", (str(self.path),))
            db.execute("PRAGMA main.cache_size=-262144")
            db.execute("BEGIN IMMEDIATE")
            try:
                staged = {key: (Completeness(value), version) for key, value, version in db.execute(
                    "SELECT context_id, completeness, version FROM stage.contexts JOIN stage.context_analysis "
                    "USING(context_key)")}
                if staged.keys() != self.contexts.keys():
                    raise ValueError("Missing or unexpected context batches")
                existing = {key: (Completeness(value), version) for key, value, version in db.execute(
                    "SELECT context_id, completeness, COALESCE(version,0) FROM main.contexts "
                    "LEFT JOIN main.context_analysis USING(context_key) WHERE snapshot_id=?", (snapshot.id,))}
                if existing and existing.keys() != staged.keys():
                    raise ValueError("Different context inventory for an existing snapshot")
                winners = set(staged)
                for key, value in existing.items():
                    if publication_rank(*value) >= publication_rank(*staged[key]):
                        staged[key] = value
                        winners.remove(key)
                published = combined_coverage(value for value, _ in staged.values())
                db.execute(
                    """INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET completeness=excluded.completeness""",
                    (snapshot.id, snapshot.workspace_id, snapshot.toolchain_digest, snapshot.config_digest, published),
                )
                db.executemany("INSERT OR IGNORE INTO files VALUES (?, ?, ?)",
                               ((snapshot.id, path, digest) for path, digest in snapshot.source_digests))
                copying = time.monotonic()
                index_seconds = 0.0
                if winners:
                    index_seconds = _publish_rows(db, snapshot.id, winners, replacing=bool(existing))
                # A pending context has no graph in this snapshot. Keep its last
                # real source only for live searches, even across successive edits.
                db.execute("""INSERT OR IGNORE INTO pending_contexts
                              SELECT c.context_key, CASE WHEN pending.context_key IS NULL THEN old.snapshot_id
                                                     ELSE pending.previous_snapshot_id END
                              FROM contexts c JOIN context_analysis a USING(context_key)
                              LEFT JOIN index_head head ON head.workspace_id=?
                              LEFT JOIN contexts old ON old.snapshot_id=head.snapshot_id
                                AND old.context_id=c.context_id AND old.snapshot_id<>c.snapshot_id
                              LEFT JOIN pending_contexts pending ON pending.context_key=old.context_key
                              WHERE c.snapshot_id=? AND a.version=?""", (snapshot.workspace_id, snapshot.id, PENDING_VERSION))
                validating = time.monotonic()
                if validate is not None:
                    validate()
                self.store._publish_head(db, snapshot)
                committing = time.monotonic()
                db.commit()
            except BaseException:
                db.rollback()
                raise

        if self.store.profile_dir is not None:
            (self.store.profile_dir / "publication").write_text(_encode({
                "publication": time.monotonic() - started,
                "prepare": copying - started,
                "copy": validating - copying - index_seconds,
                "index": index_seconds,
                "validation": committing - validating,
                "commit": time.monotonic() - committing,
            }))


class SQLiteQueryReader:
    """Indexed graph reads scoped to an existing SQLite read transaction."""

    def __init__(self, db: sqlite3.Connection, snapshot_id: str):
        self.db = db
        self.snapshot_id = snapshot_id
        rows = tuple(db.execute(
            "SELECT context_id, completeness, root_module, context_key, COALESCE(version,0), coverage FROM contexts "
            "LEFT JOIN context_analysis USING(context_key) "
            "WHERE snapshot_id=? ORDER BY context_id",
            (snapshot_id,),
        ))
        self.contexts = tuple((cid, Completeness(status)) for cid, status, *_ in rows)
        self.context_modules = tuple((cid, module) for cid, _, module, *_ in rows)
        self._keys = {cid: key for cid, _, _, key, *_ in rows}
        self.analysis_versions = tuple((cid, version) for cid, _, _, _, version, _ in rows)
        self.coverage_details = {cid: CoverageDetails.from_dict(json.loads(details))
                                 for cid, _, _, _, _, details in rows if details}
        self._terms: dict[int, dict[int, str]] = {}
        self.pending_contexts = tuple(cid for cid, version in self.analysis_versions if version == PENDING_VERSION)
        self.previous_snapshots = {}
        if self.pending_contexts:
            self.previous_snapshots = dict(db.execute(
                """SELECT context_id, previous_snapshot_id FROM pending_contexts JOIN contexts USING(context_key)
                   WHERE snapshot_id=? AND previous_snapshot_id IS NOT NULL""", (snapshot_id,)))

    def graph_gaps(self, context_id: str) -> tuple[CoverageGap, ...] | None:
        return _graph_gaps(self.db, self._keys[context_id])

    def instance(self, context_id: str, instance_id: str) -> ModuleInstance:
        row = self.db.execute("SELECT payload FROM instances WHERE context_key=? AND json_extract(payload,'$.iid')=?",
                              (self._keys[context_id], instance_id)).fetchone()
        if row is None:
            raise ValueError("Missing instance in the selected context")
        return ModuleInstance.from_dict(json.loads(row[0]))

    def diagnostics(self, context_ids: tuple[str, ...]) -> tuple[Diagnostic, ...]:
        return tuple(Diagnostic.from_dict(json.loads(payload)) for (payload,) in self.db.execute(
            "SELECT payload FROM diagnostics JOIN contexts USING(context_key) WHERE snapshot_id=? AND context_id IN ("
            + ",".join("?" for _ in context_ids) + ") ORDER BY context_id, ordinal",
            (self.snapshot_id, *context_ids),
        ))

    def lookup(self, selector: str, context_id: str | None) -> tuple[Symbol, ...]:
        scope = "snapshot_id=?" + (" AND context_id=?" if context_id is not None else "")
        params = (self.snapshot_id,) if context_id is None else (self.snapshot_id, context_id)
        fields = ["id"]
        if "!" in selector:
            fields.append("qualified_name")
        fields.append("name")
        for column in fields:
            rows = self.db.execute(
                f"SELECT {_SYMBOL_COLUMNS} FROM symbol_data WHERE {scope} AND {column}=?",
                (*params, selector),
            )
            symbols = tuple(map(_decode_symbol, rows))
            if symbols:
                return tuple(sorted(symbols, key=lambda s: (s.qualified_name, s.context_id, s.id)))
        return ()

    def search(self, text: str, context_id: str | None, limit: int, offset: int, *,
               live: bool = False) -> tuple[Symbol, ...]:
        # Treat user input as text, including punctuation meaningful to FTS5.
        words = re.findall(r"[^\W_]+", text)
        fts = " AND ".join(f'"{word}"*' for word in words)
        match = ""
        params: list = [text, text, text, text, text, text, self.snapshot_id, context_id, context_id, text, text]
        if fts:
            match = """ OR symbol_key IN (SELECT rowid FROM symbol_fts WHERE symbol_fts MATCH ?)"""
            params.append(fts)
        params.extend((limit, offset))
        scope = "snapshot_id=?"
        if live and self.previous_snapshots:
            scope = """context_key IN (
                SELECT source.context_key FROM contexts current
                LEFT JOIN pending_contexts pending ON pending.context_key=current.context_key
                JOIN contexts source ON source.context_id=current.context_id
                    AND source.snapshot_id=COALESCE(pending.previous_snapshot_id,current.snapshot_id)
                WHERE current.snapshot_id=?)"""
        rows = self.db.execute(
            f"""SELECT {_SYMBOL_COLUMNS}, CASE
                    WHEN qualified_name=? THEN 0
                    WHEN name=? THEN 1
                    WHEN lower(qualified_name)=lower(?) THEN 2
                    WHEN lower(name)=lower(?) THEN 3
                    WHEN instr(lower(name), lower(?))=1 THEN 4
                    WHEN instr(lower(qualified_name), lower(?))>0 THEN 5 ELSE 6 END AS rank
                FROM symbol_data WHERE {scope}"""
            " AND (? IS NULL OR context_id=?) AND (instr(lower(name),lower(?))>0"
            " OR instr(lower(qualified_name),lower(?))>0" + match + ")"
            " ORDER BY rank, qualified_name, context_id, id LIMIT ? OFFSET ?", params,
        )
        return tuple(_decode_symbol(row[:-1]) for row in rows)

    def adjacent(self, context_id: str, symbol_id: str, direction: str) -> Iterator[Edge]:
        endpoint = "source" if direction == "forward" else "target"
        key = self._keys[context_id]
        if key not in self._terms:
            self._terms[key] = _edge_terms(self.db, key)
        yield from _read_edges(self.db, key, self._terms[key], endpoint=endpoint, symbol_id=symbol_id)

    def symbols(self, context_id: str, ids: set[str]) -> dict[str, Symbol]:
        rows = self.db.execute(
            f"SELECT {_SYMBOL_COLUMNS} FROM symbol_data WHERE context_key=? AND id IN ("
            + ",".join("?" for _ in ids) + ")",
            (self._keys[context_id], *ids),
        )
        return {symbol.id: symbol for symbol in map(_decode_symbol, rows)}

    def proof_outlines(self, context_id: str) -> tuple[ProofOutline, ...]:
        row = self.db.execute(
            "SELECT batch FROM contexts WHERE snapshot_id=? AND context_id=?",
            (self.snapshot_id, context_id),
        ).fetchone()
        return tuple(ProofOutline.from_dict(proof) for proof in json.loads(zlib.decompress(row[0]))["proofs"])

    def module_assumptions(self, symbol: Symbol) -> tuple[Symbol, ...]:
        if symbol.span is None:
            return ()
        rows = self.db.execute(
            f"""SELECT {_SYMBOL_COLUMNS} FROM symbol_data WHERE snapshot_id=? AND context_id=?
               AND module=? AND path=? AND kind='assumption' ORDER BY id""",
            (self.snapshot_id, symbol.context_id, symbol.module, symbol.span.path),
        )
        assumptions = map(_decode_symbol, rows)
        return tuple(sorted((assumption for assumption in assumptions
                             if assumption.span and assumption.instance_id == symbol.instance_id
                             and (assumption.span.end_line, assumption.span.end_column)
                             <= (symbol.span.start_line, symbol.span.start_column)),
                            key=lambda assumption: (assumption.span.start_line, assumption.span.start_column,
                                                    assumption.id)))

    def lemma_candidates(self, goal: str, context_id: str | None) -> Iterator[tuple[Symbol, set[str], bool]]:
        words = sorted(set(re.findall(r"[^\W_]+", goal)))
        matches = set()
        if words:
            fts = " OR ".join(f'"{word}"' for word in words)
            matches = set(self.db.execute(
                """SELECT c.context_id, s.id FROM symbol_fts
                   JOIN symbols s ON s.symbol_key=symbol_fts.rowid JOIN contexts c USING(context_key)
                   WHERE symbol_fts MATCH ? AND c.snapshot_id=? AND (? IS NULL OR c.context_id=?)""",
                (fts, self.snapshot_id, context_id, context_id),
            ))
        # The formula references in the semantic graph exclude proof citations
        # and expansions. Only declared operators count as exact-name matches.
        rows = self.db.execute(
            """SELECT c.context_id, source.id, target.name
               FROM edges e JOIN contexts c USING(context_key)
               JOIN symbols source ON source.symbol_key=e.source_key
               JOIN symbols target ON target.symbol_key=e.target_key
               JOIN edge_terms kind ON kind.context_key=e.context_key AND kind.term_key=e.kind
               JOIN edge_terms detail ON detail.context_key=e.context_key AND detail.term_key=e.detail
               WHERE c.snapshot_id=? AND (? IS NULL OR c.context_id=?)
                   AND source.kind='theorem' AND target.kind='operator' AND kind.value='references'
                   AND detail.value IN ('reference','theorem_assumption','theorem_conclusion')""",
            (self.snapshot_id, context_id, context_id),
        )
        operators: dict[tuple[str, str], set[str]] = {}
        for cid, identity, name in rows:
            operators.setdefault((cid, identity), set()).add(name)
        # Include all theorems so formulas with only symbolic tokens or
        # alpha-renamed binders are considered even with no FTS word matches.
        for row in self.db.execute(
            f"""SELECT {_SYMBOL_COLUMNS} FROM symbol_data WHERE snapshot_id=?
               AND (? IS NULL OR context_id=?) AND kind='theorem'""",
            (self.snapshot_id, context_id, context_id),
        ):
            symbol = _decode_symbol(row)
            key = (symbol.context_id, symbol.id)
            yield symbol, operators.get(key, set()), key in matches
