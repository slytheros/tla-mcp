#!/usr/bin/env python3
"""Test SANY analysis directly."""

from pathlib import Path
from tla_mcp.toolchain import discover_toolchain, run_analysis, Status, ensure_runtime_dirs
import tempfile

# Ensure runtime directories exist
state_dir = ensure_runtime_dirs()
print(f"State directory: {state_dir}")

tc, errors = discover_toolchain()
print(f"Toolchain: {tc}")
print(f"Errors: {errors}")

fixture = Path("tests/fixtures/semantics/SemanticTest.tla")
print(f"Fixture exists: {fixture.exists()}")

with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
    xml_path = Path(f.name)

outcome = run_analysis(tc, fixture, (), xml_path)
print(f"Status: {outcome.status}")
print(f"Return code: {outcome.returncode}")
print(f"Output bytes: {outcome.output_bytes}")
if outcome.stderr_tail:
    print(f"Stderr: {outcome.stderr_tail[:500]}")