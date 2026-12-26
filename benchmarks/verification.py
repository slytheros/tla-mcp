"""Check the frozen verification cases against unscoped SlytherOS controls."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .slytheros.adapter import Project, digest, load_project, read_json, verify_report

WORKLOAD = Path(__file__).with_name("tasks") / "verification.json"


def selections(project: Project) -> dict[str, list[dict]]:
    workload = read_json(WORKLOAD)
    if workload["schema_version"] != 1 or workload["revision"] != project.corpus.revision:
        raise ValueError("Verification workload and project revision differ")
    suites = {}
    for selection in workload["cases"]:
        suite = selection["suite"]
        case = next((row for row in project.inventories[suite]["cases"] if row["id"] == selection["case"]), None)
        if not case or any(case.get(key) != value for key, value in selection.items()
                           if key not in ("id", "suite", "case")):
            raise ValueError(f"Inventory differs for {suite}/{selection['case']}")
        suites.setdefault(suite, []).append(selection)
    return suites


def run_controls(project: Project, python: Path, suite: str, directory: Path) -> int:
    # Only the pinned project decides how to expand, run and classify the cases.
    command = [str(python), "-B", "scripts/formal_checks.py", "controls", "--local",
               "--suite", suite, "--output", str(directory)]
    return subprocess.run(command, cwd=project.root, stdout=sys.stderr, check=False).returncode


def evaluate(project: Project, python: Path, *, run: bool = False) -> dict:
    suites = selections(project)
    results = {}
    for suite, cases in suites.items():
        directory = project.root / "build/formal" / suite
        result = results[suite] = {"project_approved": False, "cases": [
            {**case, "passed": False, "process_exit": None} for case in cases
        ]}
        try:
            if run:
                result["controls_exit"] = run_controls(project, python, suite, directory)
            report = verify_report(project, directory, python=python)
            if report.suite != suite or report.mode != "controls":
                raise ValueError(f"Expected {suite} controls")
            result.update(report_sha256=report.report_digest, runner_exit=report.runner_exit,
                          runner_message=report.runner_message, scoped=report.scoped, complete=report.complete,
                          project_approved=report.project_approved, controls_passed=report.passed,
                          total_controls=len(report.cases),
                          failed_controls=[row["case"]["id"] for row in report.cases if not row["passed"]])
            rows = {row["case"]["id"]: row for row in report.cases}
            for case in result["cases"]:
                row = rows.get(case["case"])
                if row and row["case"] in project.inventories[suite]["cases"]:
                    case.update(passed=row["passed"], process_exit=row["process"]["returncode"],
                                seconds=row["process"]["elapsed_seconds"])
            image = report.toolchain
            result["toolchain"] = {
                "image_id": image["image_id"], "image_reference": image["image_reference"],
                "input_sha256": image["input_sha256"], "java": image["packages"]["java-version.txt"].strip(),
                "tlapm": image["packages"]["tlapm-version.txt"].strip(),
                "tlapm_commit": image["lock"]["tlapm_commit"], "frontend": image["lock"]["frontend_release"],
                "jar_sha256": image["lock"]["archives"]["tla2tools.jar"]["sha256"],
                "acceptance_policy": image["acceptance_policy"],
            }
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            result["error"] = str(exc)
        result["passed"] = (result.get("controls_exit", 0) == 0 and result["project_approved"]
                            and all(case["passed"] for case in result["cases"]) and "error" not in result)
    return {"revision": project.corpus.revision, "workload_sha256": digest(WORKLOAD),
            "python": subprocess.check_output([str(python), "--version"], text=True).strip(),
            "suites": results, "passed": all(suite["passed"] for suite in results.values())}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Pinned disposable SlytherOS checkout")
    parser.add_argument("--python", type=Path, required=True, help="Approved SlytherOS Python 3.15 executable")
    parser.add_argument("--run", action="store_true", help="Run local controls before verifying their evidence")
    args = parser.parse_args()
    if not args.python.is_absolute() or not args.python.is_file():
        parser.error("Use an absolute path to the project interpreter")
    project = load_project(args.root)
    if args.run and any((project.root / "build/formal" / suite).exists() for suite in selections(project)):
        parser.error("Use a fresh checkout for --run or omit it to check retained reports")
    result = evaluate(project, args.python, run=args.run)
    print(json.dumps(result, indent=2))
    return int(not result["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
