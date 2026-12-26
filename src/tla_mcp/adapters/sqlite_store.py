"""Persistent, generation-scoped SQLite storage for the semantic index."""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import fields
from functools import partial
from pathlib import Path
from typing import Self

from tla_mcp.config import contained_path, validate_config
from tla_mcp.domain import (
    AnalysisBatch,
    Completeness,
    Diagnostic,
    Edge,
    ProofOutline,
    ResolutionContext,
    Snapshot,
    Symbol,
    WorkspaceConfig,
)
from tla_mcp.index import CacheEntry
from tla_mcp.workspace import capture_workspace, discover, workspace_identity

_SCHEMA_VERSION = 1
# Semantic IDs already incorporate the snapshot and context. Queries still
# filter by both, including for callers that supply their own symbol IDs.
_EDGE_INDEXES = {"edges_source": "source_id", "edges_target": "target_id"}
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
CREATE INDEX IF NOT EXISTS symbols_id ON symbols(snapshot_id, id);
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
CREATE TABLE IF NOT EXISTS instances (
    snapshot_id TEXT NOT NULL,
    context_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (snapshot_id, context_id, ordinal),
    FOREIGN KEY (snapshot_id, context_id) REFERENCES contexts(snapshot_id, context_id) ON DELETE CASCADE
);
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


def _fields(item):
    # Avoid recursively deep-copying the entire graph before serializing it.
    return {field.name: getattr(item, field.name) for field in fields(item)}


def _encode(item) -> str:
    return json.dumps(item, default=_fields, separators=(",", ":"))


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
                for name, column in _EDGE_INDEXES.items():
                    db.execute(f"CREATE INDEX IF NOT EXISTS {name} ON edges({column})")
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
    def _decode_batch(db: sqlite3.Connection, payload: str) -> AnalysisBatch:
        metadata = json.loads(payload)
        # Older databases store the entire graph in the context payload.
        if "symbols" in metadata:
            return AnalysisBatch.from_dict(metadata)
        key = (metadata["snapshot_id"], metadata["context_id"])
        for table in ("symbols", "edges", "instances", "diagnostics"):
            order = "rowid" if table == "symbols" else "ordinal"
            rows = db.execute(f"SELECT payload FROM {table} WHERE snapshot_id=? AND context_id=? ORDER BY {order}", key)
            metadata[table] = [json.loads(row[0]) for row in rows]
        return AnalysisBatch.from_dict(metadata)

    @staticmethod
    def _read_batches(db: sqlite3.Connection, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        rows = db.execute("SELECT batch FROM contexts WHERE snapshot_id=? ORDER BY context_id", (snapshot_id,))
        return tuple(SQLiteStore._decode_batch(db, row[0]) for row in rows)

    def read_batches(self, snapshot_id: str) -> tuple[AnalysisBatch, ...]:
        with self._connect() as db:
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM snapshots WHERE id=?", (snapshot_id,)).fetchone() is None:
                raise KeyError(snapshot_id)
            return self._read_batches(db, snapshot_id)

    def read_cache(self, workspace_id: str) -> tuple[Snapshot, dict[str, CacheEntry]]:
        """Read only closure metadata to decide reuse, without loading all graph payloads."""
        with self._connect() as db:
            db.execute("BEGIN")
            snapshot = self._open_snapshot(db, workspace_id, None)
            inputs = {key: [] for key, in db.execute(
                "SELECT context_id FROM contexts WHERE snapshot_id=?", (snapshot.id,))}
            digests = dict(snapshot.source_digests)
            for key, path in db.execute(
                "SELECT context_id, path FROM context_inputs WHERE snapshot_id=? ORDER BY context_id, path",
                (snapshot.id,),
            ):
                inputs[key].append((path, digests[path]))
            entries = {key: CacheEntry(Completeness(value), tuple(inputs[key])) for key, value in db.execute(
                "SELECT context_id, completeness FROM contexts WHERE snapshot_id=?", (snapshot.id,))}
            return snapshot, entries

    def read_batch(self, snapshot_id: str, context_id: str) -> AnalysisBatch:
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT batch FROM contexts WHERE snapshot_id=? AND context_id=?",
                             (snapshot_id, context_id)).fetchone()
            if row is None:
                raise KeyError((snapshot_id, context_id))
            return self._decode_batch(db, row[0])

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
            raise ValueError("Source snapshot changed during analysis")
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
    def _insert_batch(db: sqlite3.Connection, batch: AnalysisBatch, context: ResolutionContext) -> None:
        key = (batch.snapshot_id, batch.context_id)
        paths = json.dumps([str(path) for path in context.ordered_library_paths])
        # Millions of edges cannot fit in one SQLite TEXT value. Keep only the
        # metadata and proof outlines here, and use the indexed rows for the graph.
        metadata = {"snapshot_id": batch.snapshot_id, "context_id": batch.context_id,
                    "input_digests": batch.input_digests, "completeness": batch.completeness, "proofs": batch.proofs}
        db.execute("INSERT INTO contexts VALUES (?, ?, ?, ?, ?, ?)",
                   (*key, context.root_module, paths, batch.completeness, _encode(metadata)))
        db.executemany("INSERT INTO instances VALUES (?, ?, ?, ?)",
                       ((*key, i, _encode(instance)) for i, instance in enumerate(batch.instances)))
        db.executemany("INSERT INTO context_inputs VALUES (?, ?, ?)",
                       ((*key, path) for path, _ in batch.input_digests))
        db.executemany(
            "INSERT INTO symbols VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ((*key, s.id, s.kind, s.name, s.qualified_name, s.module, s.span.path if s.span else None,
              s.statement, _encode(s)) for s in batch.symbols),
        )
        db.executemany("INSERT INTO symbol_fts VALUES (?, ?, ?, ?, ?, ?)",
                       ((*key, s.id, s.name, s.statement, s.comments) for s in batch.symbols))
        db.executemany("INSERT INTO edges VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       ((*key, i, e.source_id, e.target_id, e.kind, e.provenance, _encode(e))
                        for i, e in enumerate(batch.edges)))
        db.executemany("INSERT INTO diagnostics VALUES (?, ?, ?, ?, ?, ?)",
                       ((*key, i, d.code, d.severity, _encode(d))
                        for i, d in enumerate(batch.diagnostics)))


_TABLES = ("contexts", "context_inputs", "symbols", "edges", "instances", "diagnostics", "symbol_fts")


def _copy_edges(db: sqlite3.Connection, condition: str) -> None:
    """Bulk-build adjacency indexes only when there are no historical edges to reindex."""
    empty = db.execute("SELECT 1 FROM main.edges LIMIT 1").fetchone() is None
    bulk = empty and db.execute("SELECT 1 FROM stage.edges LIMIT 1").fetchone() is not None
    if bulk:
        # SQLite sorts the keys once per index instead of updating two B-trees
        # for every edge. Both DDL and the copy roll back with publication.
        for name in _EDGE_INDEXES:
            db.execute(f"DROP INDEX main.{name}")
    db.execute("INSERT INTO main.edges SELECT * FROM stage.edges" + condition)
    if bulk:
        for name, column in _EDGE_INDEXES.items():
            db.execute(f"CREATE INDEX {name} ON edges({column})")


def _stage(path: Path, snapshot: Snapshot, contexts: dict, context: ResolutionContext, batch: AnalysisBatch) -> None:
    if context != contexts.get(context.id) or batch.context_id != context.id or batch.snapshot_id != snapshot.id:
        raise ValueError("Analyzer returned a batch for a different context or snapshot")
    if any(diagnostic.code == "snapshot_mismatch" for diagnostic in batch.diagnostics):
        raise ValueError("Source snapshot changed during analysis")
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
    # Each worker has its own connection. A failed write aborts the entire private publication.
    with closing(sqlite3.connect(path, timeout=300)) as db:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM contexts WHERE context_id=?", (context.id,)).fetchone():
            raise ValueError("Duplicate context batches")
        SQLiteStore._insert_batch(db, batch, context)
        db.commit()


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
        # Only the destination needs indexes, FTS and foreign-key checks. The sidecar
        # contains no committed workspace state and can be discarded on interruption.
        with store._connect() as db:
            db.execute("ATTACH DATABASE ? AS stage", (str(self.path),))
            db.execute("PRAGMA stage.journal_mode=OFF")
            for table in _TABLES:
                db.execute(f"CREATE TABLE stage.{table} AS SELECT * FROM main.{table} WHERE 0")
        self.stage = partial(_stage, self.path, snapshot, self.contexts)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        self._directory.cleanup()

    def publish(self, *, validate: Callable[[], None] | None = None) -> None:
        snapshot = self.snapshot
        with self.store._connect() as db:
            db.execute("ATTACH DATABASE ? AS stage", (str(self.path),))
            db.execute("PRAGMA main.cache_size=-262144")
            db.execute("BEGIN IMMEDIATE")
            try:
                staged = {key: Completeness(value) for key, value in db.execute(
                    "SELECT context_id, completeness FROM stage.contexts")}
                if staged.keys() != self.contexts.keys():
                    raise ValueError("Missing or unexpected context batches")
                existing = {key: Completeness(value) for key, value in db.execute(
                    "SELECT context_id, completeness FROM main.contexts WHERE snapshot_id=?", (snapshot.id,))}
                if existing and existing.keys() != staged.keys():
                    raise ValueError("Different context inventory for an existing snapshot")
                rank = {Completeness.UNAVAILABLE: 0, Completeness.PARTIAL: 1, Completeness.COMPLETE: 2}
                winners = set(staged)
                for key, value in existing.items():
                    if rank[value] >= rank[staged[key]]:
                        staged[key] = value
                        winners.remove(key)
                if all(value == Completeness.COMPLETE for value in staged.values()):
                    published = Completeness.COMPLETE
                elif all(value == Completeness.UNAVAILABLE for value in staged.values()):
                    published = Completeness.UNAVAILABLE
                else:
                    published = Completeness.PARTIAL
                db.execute(
                    """INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET completeness=excluded.completeness""",
                    (snapshot.id, snapshot.workspace_id, snapshot.toolchain_digest, snapshot.config_digest, published),
                )
                db.executemany("INSERT OR IGNORE INTO files VALUES (?, ?, ?)",
                               ((snapshot.id, path, digest) for path, digest in snapshot.source_digests))
                if winners:
                    condition = ""
                    if existing:
                        db.execute("CREATE TEMP TABLE winners(context_id TEXT PRIMARY KEY)")
                        db.executemany("INSERT INTO winners VALUES (?)", ((key,) for key in winners))
                        condition = " WHERE context_id IN (SELECT context_id FROM winners)"
                        for table in reversed(_TABLES):
                            db.execute(f"DELETE FROM main.{table}" + condition + " AND snapshot_id=?", (snapshot.id,))
                    for table in _TABLES:
                        if table == "edges":
                            _copy_edges(db, condition)
                        else:
                            db.execute(f"INSERT INTO main.{table} SELECT * FROM stage.{table}" + condition)
                if validate is not None:
                    validate()
                self.store._publish_head(db, snapshot)
                db.commit()
            except BaseException:
                db.rollback()
                raise


class SQLiteQueryReader:
    """Indexed graph reads scoped to an existing SQLite read transaction."""

    def __init__(self, db: sqlite3.Connection, snapshot_id: str):
        self.db = db
        self.snapshot_id = snapshot_id
        rows = tuple(db.execute(
            "SELECT context_id, completeness, root_module FROM contexts WHERE snapshot_id=? ORDER BY context_id",
            (snapshot_id,),
        ))
        self.contexts = tuple((key, Completeness(status)) for key, status, _ in rows)
        self.context_modules = tuple((key, module) for key, _, module in rows)

    def diagnostics(self, context_ids: tuple[str, ...]) -> tuple[Diagnostic, ...]:
        return tuple(Diagnostic.from_dict(json.loads(payload)) for (payload,) in self.db.execute(
            "SELECT payload FROM diagnostics WHERE snapshot_id=? AND context_id IN ("
            + ",".join("?" for _ in context_ids) + ") ORDER BY context_id, ordinal",
            (self.snapshot_id, *context_ids),
        ))

    def lookup(self, selector: str, context_id: str | None) -> tuple[Symbol, ...]:
        scope = "snapshot_id=?" + (" AND context_id=?" if context_id is not None else "")
        params = (self.snapshot_id,) if context_id is None else (self.snapshot_id, context_id)
        fields = [("id", "symbols_id")]
        if "!" in selector:
            fields.append(("qualified_name", "symbols_qualified"))
        fields.append(("name", "symbols_name"))
        for column, index in fields:
            rows = self.db.execute(
                f"SELECT payload FROM symbols INDEXED BY {index} WHERE {scope} AND {column}=?",
                (*params, selector),
            )
            symbols = tuple(Symbol.from_dict(json.loads(payload)) for (payload,) in rows)
            if symbols:
                return tuple(sorted(symbols, key=lambda s: (s.qualified_name, s.context_id, s.id)))
        return ()

    def search(self, text: str, context_id: str | None, limit: int, offset: int) -> tuple[Symbol, ...]:
        # Treat user input as text, including punctuation meaningful to FTS5.
        words = re.findall(r"[^\W_]+", text)
        fts = " AND ".join(f'"{word}"*' for word in words)
        match = ""
        params: list = [text, text, text, text, text, text, self.snapshot_id, context_id, context_id, text, text]
        if fts:
            match = """ OR (context_id, id) IN (SELECT context_id, symbol_id FROM symbol_fts
                                               WHERE symbol_fts MATCH ? AND snapshot_id=?)"""
            params.extend((fts, self.snapshot_id))
        params.extend((limit, offset))
        rows = self.db.execute(
            """SELECT payload, CASE
                    WHEN qualified_name=? THEN 0
                    WHEN name=? THEN 1
                    WHEN lower(qualified_name)=lower(?) THEN 2
                    WHEN lower(name)=lower(?) THEN 3
                    WHEN instr(lower(name), lower(?))=1 THEN 4
                    WHEN instr(lower(qualified_name), lower(?))>0 THEN 5 ELSE 6 END AS rank
                FROM symbols WHERE snapshot_id=?"""
            " AND (? IS NULL OR context_id=?) AND (instr(lower(name),lower(?))>0"
            " OR instr(lower(qualified_name),lower(?))>0" + match + ")"
            " ORDER BY rank, qualified_name, context_id, id LIMIT ? OFFSET ?", params,
        )
        return tuple(Symbol.from_dict(json.loads(payload)) for payload, _ in rows)

    def adjacent(self, context_id: str, symbol_id: str, direction: str) -> Iterator[Edge]:
        column, index = ("source_id", "edges_source") if direction == "forward" else ("target_id", "edges_target")
        # Explicitly select the adjacency index. Ordering by ordinal alone can
        # otherwise cause SQLite to scan the entire context once per node.
        rows = self.db.execute(
            f"""SELECT payload FROM edges INDEXED BY {index}
                WHERE snapshot_id=? AND context_id=? AND {column}=? ORDER BY ordinal""",
            (self.snapshot_id, context_id, symbol_id),
        )
        for (payload,) in rows:
            yield Edge.from_dict(json.loads(payload))

    def symbols(self, context_id: str, ids: set[str]) -> dict[str, Symbol]:
        rows = self.db.execute(
            "SELECT id, payload FROM symbols WHERE snapshot_id=? AND context_id=? AND id IN ("
            + ",".join("?" for _ in ids) + ")",
            (self.snapshot_id, context_id, *ids),
        )
        return {identity: Symbol.from_dict(json.loads(payload)) for identity, payload in rows}

    def proof_outlines(self, context_id: str) -> tuple[ProofOutline, ...]:
        row = self.db.execute(
            "SELECT batch FROM contexts WHERE snapshot_id=? AND context_id=?",
            (self.snapshot_id, context_id),
        ).fetchone()
        return tuple(ProofOutline.from_dict(proof) for proof in json.loads(row[0])["proofs"])

    def module_assumptions(self, symbol: Symbol) -> tuple[Symbol, ...]:
        if symbol.span is None:
            return ()
        rows = self.db.execute(
            """SELECT payload FROM symbols WHERE snapshot_id=? AND context_id=?
               AND module=? AND path=? AND kind='assumption' ORDER BY id""",
            (self.snapshot_id, symbol.context_id, symbol.module, symbol.span.path),
        )
        assumptions = (Symbol.from_dict(json.loads(payload)) for (payload,) in rows)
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
                """SELECT context_id, symbol_id FROM symbol_fts
                   WHERE symbol_fts MATCH ? AND snapshot_id=? AND (? IS NULL OR context_id=?)""",
                (fts, self.snapshot_id, context_id, context_id),
            ))
        # The formula references in the semantic graph exclude proof citations
        # and expansions. Only declared operators count as exact-name matches.
        rows = self.db.execute(
            """SELECT e.context_id, e.source_id, target.name
               FROM edges e JOIN symbols source ON
                   (source.snapshot_id,source.context_id,source.id)=(e.snapshot_id,e.context_id,e.source_id)
               JOIN symbols target ON
                   (target.snapshot_id,target.context_id,target.id)=(e.snapshot_id,e.context_id,e.target_id)
               WHERE e.snapshot_id=? AND (? IS NULL OR e.context_id=?)
                   AND source.kind='theorem' AND target.kind='operator' AND e.kind='references'
                   AND json_extract(e.payload,'$.detail') IN ('reference','theorem_assumption','theorem_conclusion')""",
            (self.snapshot_id, context_id, context_id),
        )
        operators: dict[tuple[str, str], set[str]] = {}
        for cid, identity, name in rows:
            operators.setdefault((cid, identity), set()).add(name)
        # Include all theorems so formulas with only symbolic tokens or
        # alpha-renamed binders are considered even with no FTS word matches.
        for cid, identity, payload in self.db.execute(
            """SELECT context_id,id,payload FROM symbols WHERE snapshot_id=?
               AND (? IS NULL OR context_id=?) AND kind='theorem'""",
            (self.snapshot_id, context_id, context_id),
        ):
            key = (cid, identity)
            yield Symbol.from_dict(json.loads(payload)), operators.get(key, set()), key in matches
