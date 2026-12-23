#!/usr/bin/env python3
"""Fail-closed execution of the R0 feasibility trial."""

import argparse
import hashlib
import os
import re
import resource
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from tla_mcp.toolchain import discover_toolchain

EXPECTED_JAR = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"


def run_bounded(command: list[str], root: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        command, cwd=root, env={**os.environ, "TLA_MCP_REQUIRE_TOOLCHAIN": "1"},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interaction", required=True, type=Path)
    parser.add_argument("--tlaps", required=True, type=Path)
    parser.add_argument("--report-dir", type=Path)
    args = parser.parse_args()
    tc, errors = discover_toolchain()
    if tc is None:
        print("; ".join(errors))
        return 1
    version = subprocess.run([tc.java, "-version"], capture_output=True, text=True, check=True).stderr
    digest = hashlib.sha256(tc.jar.read_bytes()).hexdigest()
    if 'version "17.' not in version or digest != EXPECTED_JAR:
        print(f"Required Java 17 and pinned JAR; found {version.strip()} / {digest}")
        return 1
    root = Path(__file__).resolve().parents[1]
    directory = args.report_dir or root / ".r0-trial-results"
    directory.mkdir(parents=True, exist_ok=True)
    command = ["uv", "run", "--locked", "pytest", "tests/integration/test_sany_feasibility.py", "-v"]
    start = time.monotonic()
    try:
        outcome = run_bounded(command, root, 5400)
        output = outcome.stdout + outcome.stderr
        status = outcome.returncode
        if re.search(r"\b[1-9]\d* skipped\b", output):
            status = 1
        if status == 0:
            remaining = max(0.01, 5400 - (time.monotonic() - start))
            benchmark = run_bounded(
                [sys.executable, str(root / "scripts/check_r0_interaction.py"),
                 str(args.interaction.resolve()), str(args.tlaps.resolve())],
                root, remaining,
            )
            output += "\nInteraction oracle\n" + benchmark.stdout + benchmark.stderr
            status = benchmark.returncode
    except subprocess.TimeoutExpired:
        output = "Trial exceeded 90 minutes."
        status = 1
    duration = time.monotonic() - start
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    report = directory / f"r0-trial-report-{stamp}.md"
    report.write_text(
        f"# R0 feasibility trial\n\nJava: {version.strip()}\n\nJAR SHA-256: `{digest}`\n\n"
        f"Exit: {status}, wall time: {duration:.3f}s, maximum child RSS: {peak} KiB (Linux).\n\n"
        f"```text\n{output}\n```\n"
    )
    print(output)
    print(f"Report: {report}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
