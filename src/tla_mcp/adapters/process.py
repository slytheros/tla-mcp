"""Run one approved command in a dedicated Linux verification worker."""

import ctypes
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    timed_out: bool = False
    cancelled: bool = False


def enable_subreaper() -> None:
    """Adopt orphaned grandchildren in this single-purpose worker, never in the MCP server."""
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
