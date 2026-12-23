#!/usr/bin/env python3
"""R0 Feasibility Trial Execution Script."""

import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple


def run_command(cmd: List[str], timeout: int = 300) -> Tuple[int, str, str]:
    """Run a command and return exit code, stdout, stderr."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return -1, "", "Command timed out"
    except Exception as e:
        return -1, "", str(e)


def check_toolchain() -> Dict[str, any]:
    """Check for Java and tla2tools.jar availability."""
    info = {"java_available": False, "java_version": None, "tla_tools_jar": None, "tla_tools_size": None}
    
    exit_code, stdout, stderr = run_command(["java", "-version"], timeout=10)
    if exit_code == 0:
        info["java_available"] = True
        version_line = stderr.split('\n')[0] if stderr else ""
        info["java_version"] = version_line
    
    project_root = Path(__file__).parent.parent
    possible_locations = [
        project_root / "tools" / "tla2tools.jar",
        project_root / ".tla-mcp-state" / "tla2tools.jar",
        Path.home() / ".tla-mcp" / "tla2tools.jar",
        Path("/opt/tla/tla2tools.jar"),
    ]
    
    for location in possible_locations:
        if location.exists():
            info["tla_tools_jar"] = str(location)
            info["tla_tools_size"] = location.stat().st_size
            break
    
    return info


def run_feasibility_tests() -> Dict[str, any]:
    """Run the feasibility test suite and capture results."""
    print("Running SANY feasibility tests...")
    print(f"Start time: {datetime.now().isoformat()}")
    
    start_time = time.time()
    
    exit_code, stdout, stderr = run_command(
        ["uv", "run", "--locked", "pytest", "tests/integration/test_sany_feasibility.py", "-v", "--tb=short"],
        timeout=5400
    )
    
    duration = time.time() - start_time
    
    print(f"End time: {datetime.now().isoformat()}")
    print(f"Duration: {duration:.2f} seconds")
    print(f"Exit code: {exit_code}")
    
    results = {"exit_code": exit_code, "duration_seconds": duration, "passed": 0, "skipped": 0, "failed": 0, "errors": 0, "stdout": stdout, "stderr": stderr}
    
    for line in stdout.split('\n'):
        if "PASSED" in line:
            results["passed"] += 1
        elif "SKIPPED" in line:
            results["skipped"] += 1
        elif "FAILED" in line:
            results["failed"] += 1
        elif "ERROR" in line:
            results["errors"] += 1
    
    return results


def generate_trial_report(toolchain_info: Dict, test_results: Dict) -> str:
    """Generate a comprehensive trial report."""
    project_root = Path(__file__).parent.parent
    report_dir = project_root / ".r0-trial-results"
    report_dir.mkdir(exist_ok=True)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_file = report_dir / f"r0-trial-report-{timestamp}.md"
    
    status = 'COMPLETED' if test_results['exit_code'] == 0 else 'INCOMPLETE'
    jar_size = f"{toolchain_info['tla_tools_size'] / 1024 / 1024:.2f} MB" if toolchain_info.get('tla_tools_size') else 'N/A'
    
    report = f"""# R0 Feasibility Trial Report

**Date:** {datetime.now().isoformat()}  
**Duration:** {test_results['duration_seconds']:.2f} seconds  
**Status:** {status}

## Environment

- **Java Available:** {toolchain_info['java_available']}
- **Java Version:** {toolchain_info.get('java_version', 'N/A')}
- **tla2tools.jar:** {toolchain_info.get('tla_tools_jar', 'Not found')}
- **tla2tools.jar Size:** {jar_size}

## Test Results Summary

- **Exit Code:** {test_results['exit_code']}
- **Duration:** {test_results['duration_seconds']:.2f} seconds
- **Passed:** {test_results['passed']}
- **Skipped:** {test_results['skipped']}
- **Failed:** {test_results['failed']}
- **Errors:** {test_results['errors']}

## Detailed Test Output

```
{test_results['stdout'][-5000:] if len(test_results['stdout']) > 5000 else test_results['stdout']}
```
"""
    
    report_file.write_text(report)
    print(f"\n✓ Trial report generated: {report_file}")
    
    return str(report_file)


def main():
    """Main execution function."""
    print("=" * 70)
    print("TLA+ MCP Server - R0 Feasibility Trial")
    print("=" * 70)
    print()
    
    print("Step 1: Checking toolchain availability...")
    toolchain_info = check_toolchain()
    
    print(f"  Java available: {toolchain_info['java_available']}")
    if toolchain_info['java_version']:
        print(f"  Java version: {toolchain_info['java_version']}")
    
    if toolchain_info['tla_tools_jar']:
        print(f"  tla2tools.jar: {toolchain_info['tla_tools_jar']}")
        print(f"  Size: {toolchain_info['tla_tools_size'] / 1024 / 1024:.2f} MB")
    else:
        print("  ⚠ tla2tools.jar not found - tests will be skipped")
    
    print()
    print("Step 2: Running feasibility tests...")
    test_results = run_feasibility_tests()
    print()
    
    print("Step 3: Generating trial report...")
    report_path = generate_trial_report(toolchain_info, test_results)
    print()
    
    print("=" * 70)
    print("TRIAL SUMMARY")
    print("=" * 70)
    print(f"Tests passed:  {test_results['passed']}")
    print(f"Tests skipped: {test_results['skipped']}")
    print(f"Tests failed:  {test_results['failed']}")
    print(f"Errors:        {test_results['errors']}")
    print(f"Duration:      {test_results['duration_seconds']:.2f}s")
    print()
    
    if test_results['exit_code'] == 0:
        print("✓ Trial completed successfully")
        return 0
    else:
        print("✗ Trial completed with errors or tests failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
