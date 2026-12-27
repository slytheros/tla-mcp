"""Coalesce live updates and give explicit refresh requests priority."""
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from sqlite3 import Error as SQLiteError
from threading import Lock

from tla_mcp.domain import Snapshot, WorkspaceConfig
from tla_mcp.index import AnalysisPool, ProgressCallback, SemanticIndex, SourceChanged


class _Interrupted(Exception):
    """Stop staging at a safe boundary before servicing an explicit request."""


class RefreshQueue:
    def __init__(self, index: SemanticIndex, config: WorkspaceConfig, check_config: Callable[[], None]):
        self.index = index
        self.config = config
        self.check_config = check_config
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tla-refresh")
        workers = config.execution_limits.max_workers
        self._pool = AnalysisPool(workers) if workers > 1 else None
        self._interrupt: Future[None] | None = None
        self._lock = Lock()
        self._requested = None
        self._active = None
        self._manual = 0
        self._closed = False
        self._error = None
        self._failed = None

    def status(self) -> tuple[str | None, str | None]:
        with self._lock:
            if self._active or self._manual:
                return "running", None
            if self._requested:
                return "queued", None
            if self._error:
                return "failed", self._error
            return None, None

    def schedule(self, snapshot_id: str) -> None:
        with self._lock:
            if self._closed or snapshot_id in (self._active, self._requested, self._failed):
                return
            if self._requested is None:
                self._executor.submit(self._automatic)
            self._requested = snapshot_id
            self._error = None
            self._wake_worker()

    def _wake_worker(self) -> None:
        if self._interrupt is not None and not self._interrupt.done():
            self._interrupt.set_exception(_Interrupted())

    def _checkpoint(self, *_: object) -> None:
        with self._lock:
            if self._closed or self._manual or self._requested:
                raise _Interrupted

    def _automatic(self) -> None:
        with self._lock:
            self._active, self._requested = self._requested, None
            self._interrupt = Future()
        try:
            self._checkpoint()
            self.check_config()
            self.index.refresh(self.config, progress=self._checkpoint, preserve_on_failure=True,
                               pool=self._pool, interrupt=self._interrupt)
        except (_Interrupted, SourceChanged):
            # Retry behind explicit requests. A source edit can arrive without a
            # second query, so recapture even if the reviewer has moved on.
            with self._lock:
                if not self._closed and self._requested is None:
                    self._requested = self._active
                    self._executor.submit(self._automatic)
        except (OSError, ValueError, RuntimeError, SQLiteError) as exc:
            with self._lock:
                self._failed = self._active
                self._error = str(exc)
        finally:
            with self._lock:
                self._active = None
                self._interrupt = None

    def refresh(self, module: str | None, progress: ProgressCallback | None) -> Snapshot:
        with self._lock:
            self._manual += 1
            self._wake_worker()
            self._failed = self._error = None
            task = self._executor.submit(self._explicit, module, progress)
        return task.result()

    def _explicit(self, module: str | None, progress: ProgressCallback | None) -> Snapshot:
        try:
            self.check_config()
            return self.index.refresh(self.config, module=module, progress=progress, pool=self._pool)
        finally:
            with self._lock:
                self._manual -= 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._wake_worker()
        self._executor.shutdown(wait=True, cancel_futures=True)
        if self._pool is not None:
            self._pool.close()
