"""Produce a compact, path-independent report from the full system benchmark."""

import argparse
import json
from pathlib import Path
from statistics import median

from .runner import ORACLE, QUERY_ORACLE, TASKS, _passed, _summarize_incremental, _summarize_run
from .slytheros.adapter import CORPUS, digest, manifest_digest, read_json

SETTINGS = ("workers", "processes", "module_timeout", "run_timeout", "java_heap_mib", "retry_heap_mib")


def _run(directory: Path, suite: str, number: int, roots: list[str], settings: dict, cases: list[str]) -> dict:
    run_id = f"{suite}-{number}"
    path = directory / f"{run_id}.json"
    record = read_json(path)
    spec = record["run"]
    if (spec["run_id"] != run_id or spec["suite"] != suite or spec["warm_queries"] != 100 or spec["probe"]
            or any(spec[key] != value for key, value in settings.items())):
        raise ValueError(f"Unexpected workload in {path}")
    result = record["result"]
    build = result or record["completed_build"]
    run = {"run_id": run_id, "sha256": digest(path), "status": record["status"], "passed": False,
           "process_seconds": record["process_seconds"], "peak_rss_bytes": record["peak_process_tree_rss_bytes"]}
    if build:
        coverage = build["coverage"]
        run.update(build_seconds=build["build_seconds"], database_bytes=build["database_bytes"],
                   errors=coverage["errors"], missing_roots=sorted(set(roots) - coverage["contexts"].keys()),
                   unavailable_roots=[name for name, ctx in coverage["contexts"].items()
                                      if ctx["coverage"] == "unavailable"])
    if result:
        queries = result["records"]
        failed = [case for case, samples in result["scores"].items() if not all(s["passed"] for s in samples)]
        if [query["case_id"] for query in queries] != [cases[i % len(cases)] for i in range(100)]:
            raise ValueError(f"Unexpected query sequence in {path}")
        if set(result["scores"]) != set(cases) or sum(map(len, result["scores"].values())) != len(queries):
            raise ValueError(f"Missing scores in {path}")
        passed = record["status"] == "ok" and not run["missing_roots"] and _passed(result)
        run.update(_summarize_run(record, passed), query_count=len(queries),
                   query_p95_seconds=result["query_p95_seconds"], failed_cases=failed,
                   query_failures=[item for item in queries if item["status"] != "ok"])
        if "coverage_audit" in result:
            run["coverage_audit"] = result["coverage_audit"]
        if "query_checks" in result:
            run["query_checks"] = result["query_checks"]
    return run


def _edit(directory: Path, edit: dict) -> dict:
    path = directory / f"{edit['id']}.json"
    record = read_json(path)
    if record["run"]["edit"] != edit:
        raise ValueError(f"Unexpected incremental workload in {path}")
    summary = _summarize_incremental(record)
    summary["sha256"] = digest(path)
    if record["result"]:
        change = record["result"]["incremental"]
        summary["consumers"] = change["reanalysed"]
        summary["historical_stale"] = change["historical_stale"]
    elif record["status"] == "error":
        log = (directory / f"{edit['id']}.log").read_text().splitlines()
        summary["error"] = log[-1] if log else "Worker failed without output"
    return summary


def summarize(directory: Path, retry: Path | None = None) -> dict:
    manifest = read_json(directory / "manifest.json")
    corpus = manifest["corpus"]
    pinned = read_json(CORPUS)
    suites = pinned["suites"][:6]
    if (manifest["runs"] != 3 or manifest["suites"] != suites or manifest["incremental_only"]
            or manifest["composition_probe"] or corpus["revision"] != pinned["revision"]
            or manifest["corpus_sha256"] != pinned["inputs_sha256"]
            or manifest_digest(corpus["inputs"]) != pinned["inputs_sha256"]):
        raise ValueError("Expected the three full product runs on the pinned corpus")
    navigation = TASKS / "navigation.json"
    paths = (navigation, ORACLE, QUERY_ORACLE) if manifest.get("query_coverage") else (navigation, ORACLE)
    if manifest["workloads"] != {path.name: digest(path) for path in paths}:
        raise ValueError("Navigation workload or oracle differs from the run manifest")
    workload = read_json(navigation)
    roots = {item["name"]: item["roots"] for item in corpus["suites"]}
    request = read_json(directory / "interaction-1.request.json")
    settings = {key: request[key] for key in SETTINGS}
    runs = {}
    for name in suites:
        cases = [case["id"] for case in workload["cases"] if case["suite"] == name]
        runs[name] = [_run(directory, name, number, roots[name], settings, cases) for number in range(1, 4)]
    if manifest.get("query_coverage") and any("query_checks" not in run for group in runs.values() for run in group):
        raise ValueError("Missing query coverage checks")
    edits = {edit["id"]: _edit(directory, edit) for edit in workload["incremental_edits"]}
    if retry:
        repeat = read_json(retry / "manifest.json")
        keys = ("corpus_sha256", "workloads", "java_sha256", "sany_helper_sha256", "packages")
        if not repeat["incremental_only"] or any(repeat.get(key) != manifest.get(key) for key in keys):
            raise ValueError("Retry inputs differ from the original benchmark")
        for edit in workload["incremental_edits"]:
            name = edit["id"]
            if not edits[name]["passed"]:
                previous = edits[name]
                edits[name] = _edit(retry, edit)
                edits[name]["previous_attempt"] = previous
                edits[name]["retry_manifest_sha256"] = digest(retry / "manifest.json")
                edits[name]["retry_runner_sha256"] = repeat["benchmark_code"]["benchmarks/runner.py"]
    totals = [sum(run["build_seconds"] for run in round_runs) for round_runs in zip(*runs.values(), strict=True)
              if all("build_seconds" in run for run in round_runs)]
    product = {"roots": sum(len(roots[name]) for name in suites), "build_seconds": totals,
               "median_build_seconds": median(totals) if len(totals) == 3 else None,
               "build_range_seconds": [min(totals), max(totals)] if totals else None}
    passed = all(run["passed"] for group in runs.values() for run in group) and all(
        edit["passed"] for edit in edits.values())
    return {
        "schema_version": 1, "passed": passed, "revision": corpus["revision"],
        "manifest_sha256": digest(directory / "manifest.json"),
        "environment": {key: manifest[key] for key in (
            "platform", "cpu_model", "affinity", "memory", "python", "packages", "java_version", "java_sha256",
            "sany_helper_sha256", "corpus_sha256", "workloads", "benchmark_code", "instrument")},
        "tools": {key: corpus[key] for key in ("jar_sha256", "tlaps_sha256", "capabilities")},
        "settings": settings, "product": product, "suites": runs, "incremental": edits,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--retry", type=Path, help="Include a separate incremental-only retry of failed edits")
    args = parser.parse_args()
    report = summarize(args.directory, args.retry)
    print(json.dumps(report, indent=2))
    return int(not report["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
