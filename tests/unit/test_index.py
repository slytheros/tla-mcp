import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from hashlib import sha256
from pathlib import Path
from sqlite3 import connect
from threading import Barrier, Event, Lock
from time import monotonic, sleep

import pytest

from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.domain import AnalysisBatch, Completeness, Diagnostic, Edge, EdgeKind, Symbol, SymbolKind, WorkspaceConfig
from tla_mcp.index import SemanticIndex
from tla_mcp.service import WorkspaceOperations
from tla_mcp.workspace import capture, discover


class Analyzer:
    def __init__(self):
        self.calls = []
        self.mutate = None

    def analyse(self, context, snapshot):
        self.calls.append(context.root_module)
        manifest = dict(snapshot.source_digests)
        paths = [context.root_module]
        if context.root_module == "src/A.tla":
            paths.extend(path for path in ("lib/B.tla", "lib/C.tla") if path in manifest)
        symbols = tuple(
            Symbol(str(i), sha256(f"{snapshot.id}:{context.id}:symbol:{i}".encode()).hexdigest(),
                   SymbolKind.MODULE, Path(path).stem, Path(path).stem, context_id=context.id)
            for i, path in enumerate(paths)
        )
        edges = tuple(Edge(symbols[0].id, symbol.id, EdgeKind.EXTENDS_MODULE) for symbol in symbols[1:])
        partial = context.root_module == "src/A.tla" and "lib/B.tla" not in manifest
        batch = AnalysisBatch(
            context.id, snapshot.id, symbols, edges,
            diagnostics=(Diagnostic("missing", "error", "Missing B"),) if partial else (),
            input_digests=tuple((path, manifest[path]) for path in paths),
            completeness=Completeness.PARTIAL if partial else Completeness.COMPLETE,
        )
        if self.mutate:
            self.mutate()
        return batch


@pytest.fixture
def setup(tmp_path):
    for path in ("src/A.tla", "src/Independent.tla", "lib/B.tla", "lib/C.tla"):
        file = tmp_path / path
        file.parent.mkdir(exist_ok=True)
        file.write_text(path)
    config = WorkspaceConfig(tmp_path, (Path("src"),), (Path("lib"),))
    analyzer = Analyzer()
    store = SQLiteStore(config)
    return config, analyzer, store, SemanticIndex(analyzer, store)


def test_cold_and_unchanged_refresh(setup):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    assert first == index.refresh(config)
    assert analyzer.calls == ["src/A.tla", "src/Independent.tla"]
    batches = store.read_batches(first.id)
    ids = [s.id for batch in batches for s in batch.symbols]
    assert len(ids) == len(set(ids)) == 4
    assert first.completeness == Completeness.COMPLETE


def test_refresh_reports_progress_for_new_and_reused_modules(setup):
    config, _analyzer, _store, index = setup
    events = []

    def progress(message, completed, total):
        events.append((message, completed, total))

    for action in ("Analysing", "Reusing"):
        events.clear()
        index.refresh(config, progress=progress)
        assert events == [
            ("Discovering and capturing inputs", 0, 0),
            ("Loading previous index", 0, 0),
            (f"{action} src/A.tla", 0, 2),
            (f"{action} src/Independent.tla", 1, 2),
            ("Publishing index", 2, 2),
        ]


def test_refresh_runs_at_most_the_approved_number_of_workers(setup):
    config, _, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, max_workers=2))
    for name in ("Third.tla", "Fourth.tla"):
        (config.root / "src" / name).write_text(name)
    barrier = Barrier(2, timeout=5)
    lock = Lock()
    active = peak = 0

    class ParallelAnalyzer(Analyzer):
        def analyse(self, context, snapshot):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
                return super().analyse(context, snapshot)
            finally:
                with lock:
                    active -= 1

    analyzer = ParallelAnalyzer()
    store = SQLiteStore(config)
    index = SemanticIndex(analyzer, store)
    events = []
    snapshot = index.refresh(config, progress=lambda *event: events.append(event))
    assert peak == 2
    assert len(analyzer.calls) == len(store.read_batches(snapshot.id)) == 4
    assert [completed for message, completed, _ in events if message.startswith("Analysed ")] == [1, 2, 3, 4]
    assert index.refresh(config) == snapshot
    assert len(analyzer.calls) == 4


def test_reverse_closure_and_snapshot_scoped_reuse(setup):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    (config.root / "lib/C.tla").write_text("changed transitive import")
    analyzer.calls.clear()
    second = index.refresh(config)
    assert analyzer.calls == ["src/A.tla"]
    fresh = Analyzer()
    assert store.read_batches(second.id) == tuple(
        sorted((fresh.analyse(c, second) for c in discover(config)), key=lambda b: b.context_id)
    )
    assert store.open_snapshot(first.workspace_id, first.id) == first


def test_deletion_removes_edges_and_publishes_partial(setup):
    config, _analyzer, store, index = setup
    first = index.refresh(config)
    (config.root / "lib/B.tla").unlink()
    second = index.refresh(config)
    assert second.completeness == Completeness.PARTIAL
    assert sum(len(b.edges) for b in store.read_batches(second.id)) == 1
    assert sum(len(b.edges) for b in store.read_batches(first.id)) == 2
    assert any(b.diagnostics for b in store.read_batches(second.id))


def test_source_change_during_analysis_preserves_head(setup):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    source = config.root / "src/A.tla"
    source.write_text("second")
    analyzer.mutate = lambda: source.write_text("third")
    with pytest.raises(ValueError, match="changed"):
        index.refresh(config)
    assert store.open_snapshot(first.workspace_id) == first


def test_source_change_during_parallel_analysis_preserves_head(setup):
    config, analyzer, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, max_workers=2))
    store = SQLiteStore(config)
    index = SemanticIndex(analyzer, store)
    first = index.refresh(config)
    source = config.root / "src/A.tla"
    source.write_text("second")
    (config.root / "src/Independent.tla").write_text("second")
    analyzer.mutate = lambda: source.write_text("third")
    with pytest.raises(ValueError, match="changed"):
        index.refresh(config)
    assert store.open_snapshot(first.workspace_id) == first


def test_library_reorder_isolated(setup):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    (config.root / "other").mkdir()
    (config.root / "other/B.tla").write_text("shadow")
    reordered = replace(config, module_search_paths=(Path("other"), Path("lib")))
    other_store = SQLiteStore(reordered)
    analyzer.calls.clear()
    second = SemanticIndex(analyzer, other_store).refresh(reordered)
    assert second.workspace_id != first.workspace_id
    assert analyzer.calls == ["src/A.tla", "src/Independent.tla"]
    assert store.open_snapshot(first.workspace_id) == first


def test_candidate_addition_invalidates_resolution(setup):
    config, analyzer, _store, index = setup
    index.refresh(config)
    (config.root / "src/B.tla").write_text("shadows library")
    analyzer.calls.clear()
    index.refresh(config)
    assert "src/A.tla" in analyzer.calls


def test_invalid_batch_input_rejected(setup):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    (config.root / "src/A.tla").write_text("new")
    snapshot = capture(config, discover(config))
    batch = analyzer.analyse(discover(config)[0], snapshot)
    with pytest.raises(ValueError, match="input"):
        store.replace_snapshot(snapshot, (replace(batch, input_digests=(("outside.tla", "hash"),)),))
    assert store.open_snapshot(first.workspace_id) == first


def staged_contexts(store):
    """Report how many batches each live sidecar has streamed so far."""
    counts = []
    for directory in sorted(store.state_dir.glob("stage-*")):
        db = connect(directory / "stage.sqlite3")
        try:
            counts.append(db.execute("SELECT COUNT(*) FROM contexts").fetchone()[0])
        finally:
            db.close()
    return len(counts), tuple(counts)


def test_refresh_streams_each_completed_batch_before_the_next(setup):
    config, analyzer, store, index = setup
    seen = []
    analyzer.mutate = lambda: seen.append(staged_contexts(store))
    index.refresh(config)
    # Nothing is staged during the first analysis; the second sees the first batch on disk.
    assert seen == [(1, (0,)), (1, (1,))]
    assert not list(store.state_dir.glob("stage-*"))


@pytest.mark.parametrize("workers", [1, 4])
def test_refresh_does_not_retain_batches_until_publish(setup, workers):
    config, _, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, max_workers=workers))
    for name in ("Third.tla", "Fourth.tla"):
        (config.root / "src" / name).write_text(name)
    batches = []

    class TrackedBatch(AnalysisBatch):
        __slots__ = ("__weakref__",)

    class TrackingAnalyzer(Analyzer):
        def analyse(self, context, snapshot):
            source = super().analyse(context, snapshot)
            batch = TrackedBatch(**{f.name: getattr(source, f.name) for f in fields(source)})
            batches.append(weakref.ref(batch))
            return batch

    def progress(message, completed, total):
        if message == "Publishing index":
            assert len(batches) == total == completed
            assert all(batch() is None for batch in batches)

    index = SemanticIndex(TrackingAnalyzer(), SQLiteStore(config))
    index.refresh(config, progress=progress)
    assert len(batches) == 4


def test_unchanged_refresh_advances_the_head_without_a_publication(setup, monkeypatch):
    config, analyzer, store, index = setup
    first = index.refresh(config)
    analyzer.calls.clear()
    opened = []
    original = store.open_publication
    monkeypatch.setattr(
        store, "open_publication",
        lambda snapshot, contexts=(): opened.append(snapshot.id) or original(snapshot, contexts),
    )
    assert index.refresh(config) == first
    assert analyzer.calls == []
    assert opened == []
    assert store.read_batches(first.id)
    assert not list(store.state_dir.glob("stage-*"))


def test_analysis_failure_midway_preserves_head_and_removes_sidecar(setup):
    config, _analyzer, store, index = setup
    first = index.refresh(config)
    (config.root / "lib/C.tla").write_text("changed transitive import")
    snapshot = capture(config, discover(config))
    assert snapshot.id != first.id

    class FailingAnalyzer(Analyzer):
        def analyse(self, context, captured):
            if context.root_module == "src/A.tla":
                raise RuntimeError("analyzer exploded")
            return super().analyse(context, captured)

    index = SemanticIndex(FailingAnalyzer(), store)
    with pytest.raises(RuntimeError, match="analyzer exploded"):
        index.refresh(config)
    assert store.open_snapshot(first.workspace_id) == first
    with pytest.raises(KeyError):
        store.read_batches(snapshot.id)
    assert not list(store.state_dir.glob("stage-*"))


def test_parallel_refresh_streams_and_publishes_every_context(setup):
    config, _analyzer, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, max_workers=2))
    for name in ("Third.tla", "Fourth.tla"):
        (config.root / "src" / name).write_text(name)
    store = SQLiteStore(config)
    analyzer = Analyzer()
    snapshot = SemanticIndex(analyzer, store).refresh(config)
    assert sorted(analyzer.calls) == ["src/A.tla", "src/Fourth.tla", "src/Independent.tla", "src/Third.tla"]
    fresh = Analyzer()
    assert store.read_batches(snapshot.id) == tuple(
        sorted((fresh.analyse(c, snapshot) for c in discover(config)), key=lambda b: b.context_id)
    )
    assert not list(store.state_dir.glob("stage-*"))


def test_parallel_failure_publishes_nothing(setup):
    config, _analyzer, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, max_workers=2))
    store = SQLiteStore(config)
    first = SemanticIndex(Analyzer(), store).refresh(config)
    (config.root / "src/A.tla").write_text("second")
    (config.root / "src/Independent.tla").write_text("second")
    snapshot = capture(config, discover(config))

    class FailingAnalyzer(Analyzer):
        def analyse(self, context, captured):
            if context.root_module == "src/A.tla":
                raise RuntimeError("analyzer exploded")
            return super().analyse(context, captured)

    index = SemanticIndex(FailingAnalyzer(), store)
    with pytest.raises(RuntimeError, match="analyzer exploded"):
        index.refresh(config)
    assert store.open_snapshot(first.workspace_id) == first
    with pytest.raises(KeyError):
        store.read_batches(snapshot.id)
    assert not list(store.state_dir.glob("stage-*"))


def test_refresh_loads_only_reused_batches(setup, monkeypatch):
    config, _analyzer, store, index = setup
    first = index.refresh(config)
    reads = []
    original = store.read_batch

    def read(snapshot_id, context_id):
        reads.append((snapshot_id, context_id))
        return original(snapshot_id, context_id)

    monkeypatch.setattr(store, "read_batch", read)
    monkeypatch.setattr(store, "read_generation", lambda *_: pytest.fail("Bulk graph read during refresh"))
    assert index.refresh(config) == first
    assert reads == []
    (config.root / "lib/B.tla").write_text("new input")
    second = index.refresh(config)
    independent = next(c for c in discover(config) if c.root_module == "src/Independent.tla")
    assert reads == [(first.id, independent.id)]
    assert second.id != first.id
    assert len(store.read_batches(second.id)) == 2


def test_oom_retries_once_and_keeps_other_failures(setup):
    config, _analyzer, store, _ = setup
    retry = Analyzer()

    class Failing(Analyzer):
        def analyse(self, context, snapshot):
            code = "oom" if context.root_module == "src/A.tla" else "timeout"
            return AnalysisBatch(context.id, snapshot.id, diagnostics=(Diagnostic(code, "error", code),))

    index = SemanticIndex(Failing(), store, oom_retry=retry)
    events = []
    snapshot = index.refresh(config, progress=lambda *event: events.append(event))
    assert retry.calls == ["src/A.tla"]
    assert [message for message, _, _ in events if message.startswith("Retrying")] == ["Retrying OOM src/A.tla"]
    batches = store.read_batches(snapshot.id)
    assert sorted(batch.completeness for batch in batches) == ["complete", "unavailable"]
    assert [d.code for batch in batches for d in batch.diagnostics] == ["timeout"]
    assert snapshot.completeness == "partial"


@pytest.fixture
def live_service(setup):
    config, analyzer, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, enabled=True))
    store = SQLiteStore(config)
    service = WorkspaceOperations(config, store, SemanticIndex(analyzer, store), lambda: None)
    service.enable_background_refresh()
    try:
        yield service, analyzer
    finally:
        service.close()


def test_live_queries_share_refresh_and_recapture_new_edits(live_service):
    service, analyzer = live_service
    config = service.config
    first = service.refresh_index()
    source = config.root / "src/A.tla"
    source.write_text("second")
    started, resume, finished = Event(), Event(), Event()
    analyzer.calls.clear()

    def pause():
        if len(analyzer.calls) == 1:
            started.set()
            assert resume.wait(5)
        else:
            finished.set()

    analyzer.mutate = pause
    try:
        assert service.search_symbols("A", first.snapshot_id).items
        assert not analyzer.calls
        assert service.search_symbols("A").items[0]["stale"]
        assert started.wait(5)
        assert service.search_symbols("A").refresh_state == "running"
        assert service.search_symbols("A").items[0]["stale"]
        assert analyzer.calls == ["src/A.tla"]
        source.write_text("third")
        resume.set()
        assert finished.wait(5)
        deadline = monotonic() + 5
        while service.workspace_status().refresh_state and monotonic() < deadline:
            sleep(0.01)
        assert service.workspace_status().snapshot_id != first.snapshot_id
        assert analyzer.calls == ["src/A.tla", "src/A.tla"]
        assert not service.search_symbols("A").stale
    finally:
        resume.set()


def test_targeted_refresh_prioritizes_pending_work(live_service, monkeypatch):
    service, analyzer = live_service
    config = service.config
    service.refresh_index()
    for path in ("src/A.tla", "src/Independent.tla"):
        (config.root / path).write_text("changed")
    analyzer.calls.clear()
    started, resume = Event(), Event()

    def pause():
        if len(analyzer.calls) == 1:
            started.set()
            assert resume.wait(5)

    analyzer.mutate = pause
    try:
        service.search_symbols("A")
        assert started.wait(5)
        queue = service._refresh_queue
        with ThreadPoolExecutor(max_workers=1) as executor:
            # Signal once the explicit request has joined the worker queue.
            queued = Event()
            submit = queue._executor.submit

            def notify(*args, **kwargs):
                task = submit(*args, **kwargs)
                queued.set()
                return task

            monkeypatch.setattr(queue._executor, "submit", notify)
            target = executor.submit(service.refresh_index, "src/Independent.tla")
            assert queued.wait(5)
            resume.set()
            assert target.result(timeout=5).snapshot_id
        deadline = monotonic() + 5
        while service.workspace_status().refresh_state and monotonic() < deadline:
            sleep(0.01)
        assert analyzer.calls == ["src/A.tla", "src/Independent.tla", "src/A.tla"]
        assert not service.workspace_status().stale
    finally:
        resume.set()


def test_failed_live_analysis_keeps_the_previous_graph(live_service, monkeypatch):
    service, analyzer = live_service
    first = service.refresh_index()
    (service.config.root / "src/A.tla").write_text("changed")

    def unavailable(context, snapshot):
        return AnalysisBatch(context.id, snapshot.id, diagnostics=(Diagnostic("timeout", "error", "Timed out"),))

    monkeypatch.setattr(analyzer, "analyse", unavailable)
    service.search_symbols("A")
    deadline = monotonic() + 5
    while service.workspace_status().refresh_state != "failed" and monotonic() < deadline:
        sleep(0.01)
    result = service.search_symbols("A")
    assert result.refresh_state == "failed"
    assert result.snapshot_id == first.snapshot_id
    assert result.items[0]["stale"]
    assert any(d["code"] == "refresh_failed" for d in result.diagnostics)


def test_parallel_refresh_publishes_target_before_blocked_module(setup, monkeypatch):
    config, analyzer, _, _ = setup
    config = replace(config, execution_limits=replace(config.execution_limits, enabled=True, max_workers=2))
    store = SQLiteStore(config)
    service = WorkspaceOperations(config, store, SemanticIndex(analyzer, store), lambda: None)
    service.enable_background_refresh()
    blocked, release, queued = Event(), Event(), Event()
    lock = Lock()
    active = peak = 0
    try:
        (config.root / "src/Proof.tla").write_text("old proof")
        (config.root / "src/User.tla").write_text("EXTENDS Proof")
        first = service.refresh_index()
        for module in ("A", "Independent", "Proof", "User"):
            (config.root / f"src/{module}.tla").write_text("EXTENDS Proof\nchanged" if module == "User" else "changed")
        analyse = analyzer.analyse

        def pause(context, snapshot):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                if context.root_module == "src/A.tla":
                    blocked.set()
                    assert release.wait(10)
                if context.root_module == "src/Independent.tla":
                    assert blocked.wait(5)
                    assert queued.wait(5)
                return analyse(context, snapshot)
            finally:
                with lock:
                    active -= 1

        monkeypatch.setattr(analyzer, "analyse", pause)
        submit = service._refresh_queue._executor.submit

        def notify(*args, **kwargs):
            future = submit(*args, **kwargs)
            queued.set()
            return future

        service.search_symbols("Proof")
        assert blocked.wait(5)
        monkeypatch.setattr(service._refresh_queue._executor, "submit", notify)
        with ThreadPoolExecutor(max_workers=1) as requests:
            try:
                target = requests.submit(service.refresh_index, "src/Proof.tla")
                partial = target.result(timeout=3)
                assert partial.snapshot_id != first.snapshot_id
                assert partial.completeness == "partial"
                assert service.search_symbols("Proof", partial.snapshot_id).items
                assert service.search_symbols("User", partial.snapshot_id).items
                assert not service.search_symbols("A", partial.snapshot_id).items
                assert peak == 2
            finally:
                release.set()
        deadline = monotonic() + 5
        while service.workspace_status().refresh_state and monotonic() < deadline:
            sleep(0.01)
        assert not service.workspace_status().stale
        assert peak == 2
    finally:
        release.set()
        queued.set()
        service.close()
