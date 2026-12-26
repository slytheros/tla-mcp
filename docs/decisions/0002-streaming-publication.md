# Decision 0002 — Streaming snapshot publication

**Status:** Accepted, 24 December 2026.

`SemanticIndex.refresh` no longer accumulates every completed batch in memory before publishing. The store exposes `open_publication(snapshot, contexts)`, which returns a `SnapshotPublication` that streams each validated batch into a sidecar database and publishes the whole generation in one atomic step.

## Rationale

The bulk `replace_snapshot(snapshot, batches, ...)` interface forces the caller to hold the complete generation resident: peak memory grew with the number of resolved contexts even though each batch becomes durable the moment its context finishes analysis. With parallel analysis the peak was additionally multiplied by the worker count, because every in-flight batch stayed live until the slowest worker returned.

## Decision

`SQLiteStore.open_publication` returns a `SnapshotPublication` bound to a `stage-*` directory under the store's state directory:

- `stage(context, batch)` validates the batch against the captured snapshot (manifest match, root module present, no duplicate context) and persists it to the sidecar. Staging is serialised by a lock because batches arrive from analysis worker threads.
- `publish()` selects, per context, the better of the previously published batch and the staged batch, copies the winners into the main database inside `BEGIN IMMEDIATE`, re-enforces foreign keys, updates completeness and advances HEAD in the same transaction. Any failure rolls back and leaves the previous HEAD intact.
- `close()` removes the sidecar. The publication is safe to use as a context manager.

The sidecar runs with foreign keys disabled so batches can be written in completion order; `files` rows are inserted with `INSERT OR IGNORE` before the context rows they reference, and the main database's constraints are re-checked during publication.

Completed batches are staged and dropped **inside** the worker. The analysis callable returns nothing, so a `Future` never pins a batch; without this the parallel path would retain every batch for the duration of the run and the streaming would be ineffective.

An unchanged refresh calls `advance_head` to revalidate the snapshot and update the head. It opens no sidecar and republishes no batches.

## Evidence

A retention probe over a synthetic workspace counted live `AnalysisBatch` objects at the `Publishing index` progress event. At the previous HEAD all batches remained live for both the serial and the four-worker run. With streaming publication zero batches remain live in either configuration. `test_refresh_does_not_retain_batches_until_publish` in `tests/unit/test_index.py` tracks four synthetic batches with weak references and checks that all have been released at publication with one and four workers.

### Corpus benchmark

Three cold four-worker builds each against the corpus at `bcc5761c`, `--runs 3`, medians below.

| Suite | HEAD build | Streaming build | HEAD peak RSS | Streaming peak RSS |
| --- | --- | --- | --- | --- |
| interaction | 42.88 s | 47.38 s (+10.5%) | 0.946 GiB | 0.932 GiB |
| S05-leaf (incremental) | 87.07 s | 112.17 s (+28.8%) | n/a | n/a |
| S05-import (incremental) | 134.70 s | 156.07 s (+15.9%) | n/a | n/a |

Peak RSS is reported as process-tree high-water mark; the `interaction` ranges overlap (HEAD 0.905-1.159 GiB, streaming 0.912-1.013 GiB).

**Peak RSS does not confirm the retention win, and cannot.** The measured peak is dominated by the Java SANY subprocess, which runs under a 1024 MiB heap cap, so Python-side batch retention is invisible at this corpus size. The retention claim rests on the unit probe, not on these figures. Published databases also match (0.607 vs 0.611 GiB), confirming the two paths write equivalent content.

**Streaming costs wall time.** The staging write and the copy-in during `publish` add roughly 10% to a full build and 16-29% to incremental refreshes, where the retained set is smaller and the extra pass is proportionally larger. This change trades throughput for bounded retention.

### Sidecar durability

An earlier revision of this change set ran the sidecar under SQLite's default rollback journal with `isolation_level=None`. Every staged insert was therefore its own fsync'd transaction, and the four-worker `faults` build took 67.4 s against 4.9 s at HEAD — a 14x regression that the first benchmark run exposed. The sidecar now sets `journal_mode=OFF` and `synchronous=OFF`: it is a disposable file that no other process reads, and losing it only means no publication occurs. With that, `faults` measured 5.0 s against 4.9 s at HEAD and `interaction` 47.4 s against 42.9 s.

The locked suite passed 203 tests with 5 skipped and Ruff reported no findings.