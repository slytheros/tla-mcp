"""Persistent, generation-scoped SQLite storage for the semantic index."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import AnalysisBatch, Completeness, ResolutionContext, Snapshot, WorkspaceConfig
from tla_mcp.index import coverage
from tla_mcp.workspace import capture, discover, workspace_identity

_SCHEMA_VERSION = 1
_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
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
CREATE TABLE IF NOT EXISTS contexts (
    snapshot_id TEXT NOT NULL REFERENCES snapshots(id) ON DELETE CASCADE,
    context_id TEXT NOT NULL,
    root_module TEXT NOT NULL,
    library_paths TEXT NOT NULL,
    completeness TEXT NOT NULL,
    batch TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id)
);
CREATE INDEX IF NOT EXISTS contexts_root ON contexts(snapshot_id, root_module);
CREATE TABLE IF NOT EXISTS context_inputs (
    snapshot_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    path TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id, path),
    FOREIGN KEY (snapshot_id, context_id) REFERENCES contexts(snapshot_id, context_id) ON DELETE CASCADE,
    FOREIGN KEY (snapshot_id, path) REFERENCES files(snapshot_id, path)
);
CREATE INDEX IF NOT EXISTS context_inputs_path ON context_inputs(snapshot_id, path);
CREATE TABLE IF NOT EXISTS symbols (
    snapshot_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    module TEXT NOT NULL,
    path TEXT,
    statement TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id, id),
    FOREIGN KEY (snapshot_id, context_id) REFERENCES contexts(snapshot_id, context_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(snapshot_id, name);
CREATE INDEX IF NOT EXISTS symbols_qualified ON symbols(snapshot_id, qualified_name);
CREATE INDEX IF NOT EXISTS symbols_module ON symbols(snapshot_id, module, path);
CREATE VIRTUAL TABLE IF NOT EXISTS symbol_fts USING fts5(
    snapshot_id UNINDEXED, context_id UNINDEXED, symbol_id UNINDEXED,
    name, statement, comments
);
CREATE TABLE IF NOT EXISTS edges (
    snapshot_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    provenance TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id, ordinal),
    FOREIGN KEY (snapshot_id, context_id, source_id)
        REFERENCES symbols(snapshot_id, context_id, id) ON DELETE CASCADE,
    FOREIGN KEY (snapshot_id, context_id, target_id)
        REFERENCES symbols(snapshot_id, context_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS edges_source ON edges(snapshot_id, context_id, source_id);
CREATE INDEX IF NOT EXISTS edges_target ON edges(snapshot_id, context_id, target_id);
CREATE TABLE IF NOT EXISTS diagnostics (
    snapshot_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id, ordinal),
    FOREIGN KEY (snapshot_id, context_id) REFERENCES contexts(snapshot_id, context_id) ON DELETE CASCADE
);
"""


class SQLiteStore:
    """Store one approved workspace configuration in its designated state directory."""

    def __init__(self, workspace: WorkspaceConfig):
        config = validate_config(workspace)
        self.config = config
        self.workspace_id, self.config_digest = workspace_identity(config)
        self.state_dir = config.state_dir
        self.path = self.state_dir / f"index-{self.workspace_id}.sqlite3"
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
                if versions and versions != [(_SCHEMA_VERSION,)]:
                    raise ValueError(f"Unsupported index schema version: {versions}")
                if not versions:
                    db.execute("INSERT INTO schema_version VALUES (?)", (_SCHEMA_VERSION,))
                for statement in _SCHEMA.split(";"):
                    if statement.strip():
                        db.execute(statement)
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
    def _read_batches(db: sqlite3.Connection, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        rows = db.execute("SELECT batch FROM contexts WHERE snapshot_id=? ORDER BY context_id", (snapshot_id,))
        return tuple(AnalysisBatch.from_dict(json.loads(row[0])) for row in rows)

    def read_batches(self, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM snapshots WHERE id=?", (snapshot_id,)).fetchone() is None:
                raise KeyError(snapshot_id)
            return self._read_batches(db, snapshot_id)

    def read_generation(
        self, workspace_id: str, snapshot_id: str | None = None,
    ) -> tuple[Snapshot, tuple[AnalysisBatch, ...]]:
        """Read coverage and graph from the same transaction, including during retries."""
        with self._connect() as db:
            db.execute("BEGIN")
            snapshot = self._open_snapshot(db, workspace_id, snapshot_id)
            return snapshot, self._read_batches(db, snapshot.id)

    def replace_snapshot(
        self, snapshot: Snapshot, batches: tuple[AnalysisBatch, ...], *,
        contexts: tuple[ResolutionContext, ...] = (), validate: Callable[[], None] | None = None,
    ) -> None:
        """Publish every context together, retaining all other snapshot generations."""
        if snapshot.workspace_id != self.workspace_id or snapshot.config_digest != self.config_digest:
            raise ValueError("Snapshot belongs to a different workspace configuration")
        context_map = {context.id: context for context in (contexts or discover(self.config))}
        batch_ids = {batch.context_id for batch in batches}
        if len(batch_ids) != len(batches):
            raise ValueError("Duplicate context batches")
        manifest = dict(snapshot.source_digests)
        for batch in batches:
            if batch.snapshot_id != snapshot.id:
                raise ValueError("Batch belongs to a different snapshot")
            if any(manifest.get(path) != digest for path, digest in batch.input_digests):
                raise ValueError("Batch input is missing from or differs from the captured manifest")
            context = context_map.get(batch.context_id)
            if (
                context and (batch.symbols or batch.completeness == Completeness.COMPLETE)
                and context.root_module not in dict(batch.input_digests)
            ):
                raise ValueError("Batch input closure is missing its root module")
            ids = {symbol.id for symbol in batch.symbols}
            if len(ids) != len(batch.symbols):
                raise ValueError("Duplicate semantic identity within context")
            if any(symbol.context_id != batch.context_id for symbol in batch.symbols):
                raise ValueError("Symbol belongs to a different context")
            if any(edge.source_id not in ids or edge.target_id not in ids for edge in batch.edges):
                raise ValueError("Semantic edge has a missing endpoint")
        if batch_ids != context_map.keys():
            raise ValueError("Missing or unexpected context batches")

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = self._read_batches(db, snapshot.id)
                if existing:
                    # The first publication of each context at a coverage level is stable.
                    # Concurrent retries may improve coverage without discarding a better graph.
                    prior = {batch.context_id: batch for batch in existing}
                    if prior.keys() != batch_ids:
                        raise ValueError("Different context inventory for an existing snapshot")
                    rank = {Completeness.UNAVAILABLE: 0, Completeness.PARTIAL: 1, Completeness.COMPLETE: 2}
                    batches = tuple(
                        prior[batch.context_id]
                        if rank[prior[batch.context_id].completeness] >= rank[batch.completeness] else batch
                        for batch in batches
                    )

                # Stage changed data, keeping other snapshots and the existing head intact.
                if existing != tuple(sorted(batches, key=lambda batch: batch.context_id)) or db.execute(
                    "SELECT 1 FROM snapshots WHERE id=?", (snapshot.id,)
                ).fetchone() is None:
                    db.execute("DELETE FROM symbol_fts WHERE snapshot_id=?", (snapshot.id,))
                    db.execute("DELETE FROM contexts WHERE snapshot_id=?", (snapshot.id,))
                    db.execute("DELETE FROM files WHERE snapshot_id=?", (snapshot.id,))
                    db.execute(
                        """INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(id) DO UPDATE SET completeness=excluded.completeness""",
                        (snapshot.id, snapshot.workspace_id, snapshot.toolchain_digest, snapshot.config_digest,
                         coverage(batches)),
                    )
                    db.executemany("INSERT INTO files VALUES (?, ?, ?)",
                                   ((snapshot.id, path, digest) for path, digest in snapshot.source_digests))
                    for batch in batches:
                        self._insert_batch(db, batch, context_map[batch.context_id])
                if validate is not None:
                    validate()
                if capture(self.config, discover(self.config)) != snapshot:
                    raise ValueError("Source snapshot changed during analysis")
                db.execute(
                    """INSERT INTO index_head VALUES (?, ?)
                       ON CONFLICT(workspace_id) DO UPDATE SET snapshot_id=excluded.snapshot_id""",
                    (snapshot.workspace_id, snapshot.id),
                )
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def _insert_batch(db: sqlite3.Connection, batch: AnalysisBatch, context: ResolutionContext) -> None:
        key = (batch.snapshot_id, batch.context_id)
        paths = json.dumps([str(path) for path in context.ordered_library_paths])
        db.execute("INSERT INTO contexts VALUES (?, ?, ?, ?, ?, ?)",
                   (*key, context.root_module, paths, batch.completeness, json.dumps(asdict(batch))))
        db.executemany("INSERT INTO context_inputs VALUES (?, ?, ?)",
                       ((*key, path) for path, _ in batch.input_digests))
        db.executemany(
            "INSERT INTO symbols VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ((*key, s.id, s.kind, s.name, s.qualified_name, s.module, s.span.path if s.span else None,
              s.statement, json.dumps(asdict(s))) for s in batch.symbols),
        )
        db.executemany("INSERT INTO symbol_fts VALUES (?, ?, ?, ?, ?, ?)",
                       ((*key, s.id, s.name, s.statement, s.comments) for s in batch.symbols))
        db.executemany("INSERT INTO edges VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ((*key, i, e.source_id, e.target_id, e.kind, e.provenance, json.dumps(asdict(e)))
                        for i, e in enumerate(batch.edges)))
        db.executemany("INSERT INTO diagnostics VALUES (?, ?, ?, ?, ?, ?)",
                       ((*key, i, d.code, d.severity, json.dumps(asdict(d)))
                        for i, d in enumerate(batch.diagnostics)))
