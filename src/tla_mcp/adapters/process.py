"""Supervise verification workers and tool processes in an isolated Linux monitor."""

import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path

from tla_mcp.verification_policy import Execution, Verdict


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    timed_out: bool = False
    cancelled: bool = False


def enable_subreaper() -> None:
    """Adopt orphaned grandchildren in the monitor, never in the MCP server."""
    if sys.platform != "linux":
        raise OSError("Verification requires a Linux process supervisor")
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "Cannot enable process tree reaping")


def run_process(command: list[str], work: Path, timeout: float, cancelled: Callable[[], bool]) -> ProcessResult:
    if cancelled():
        return ProcessResult(-1, cancelled=True)
    deadline = time.monotonic() + timeout
    env = {"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "HOME": str(work), "TMPDIR": str(work)}
    with (work / "stdout").open("xb") as out, (work / "stderr").open("xb") as err:
        proc = subprocess.Popen(
            command, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True
        )
        stopped = expired = False
        try:
            # Keep the leader unreaped until the group is killed, so its ID cannot be reused.
            while not os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                stopped = cancelled()
                expired = time.monotonic() >= deadline
                if stopped or expired:
                    break
                time.sleep(0.05)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            while True:
                try:
                    os.waitpid(-proc.pid, 0)
                except ChildProcessError:
                    break
    return ProcessResult(proc.returncode, timed_out=expired, cancelled=stopped)


def _worker(channel, parent_channel, owner, execute):
    # Only the monitor owns the lease. The worker requests commands over a
    # private pipe, so a tool cannot start outside the monitor's cleanup scope.
    parent_channel.close()
    if owner is not None:
        os.close(owner)

    def run(command: list[str], work: Path, timeout: float) -> ProcessResult:
        channel.send((command, work, timeout))
        return channel.recv()

    with channel:
        channel.send(execute(run))


def monitor(execute, stopped: Callable[[], bool], owner: int | None) -> Execution:
    """Own every tool launch and reap the tool group even if the worker exits."""
    enable_subreaper()
    context = get_context("fork")
    parent, child = context.Pipe()
    worker = context.Process(target=_worker, args=(child, parent, owner, execute))
    with parent, child:
        worker.start()
        child.close()
        try:
            while True:
                message = parent.recv()
                if isinstance(message, Execution):
                    worker.join()
                    if worker.exitcode == 0:
                        return message
                    break
                command, work, timeout = message
                result = run_process(command, work, timeout, lambda: not worker.is_alive() or stopped())
                if not worker.is_alive():
                    break
                parent.send(result)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join()
            worker.close()
    return Execution(Verdict("tool_error", "Verification worker exited unexpectedly"))
