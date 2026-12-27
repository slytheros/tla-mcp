"""Run the pinned navigation workload. Invoke with python -m benchmarks.runner."""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from importlib.metadata import version
from pathlib import Path
from statistics import median

from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.domain import ExecutionLimits
from tla_mcp.main import WorkspaceService

from .coverage import audit
from .profile import profile_build
from .score import BenchmarkRecord, Fact, OracleEntry, score
from .slytheros.adapter import CORPUS, digest, manifest_digest, prepare_corpus, read_json, suite_config, validate_tools

TASKS = Path(__file__).with_name("tasks")
ORACLE = CORPUS.with_name("oracle.json")
QUERY_ORACLE = TASKS / "query-coverage.json"
REPO = Path(__file__).resolve().parents[1]
SAMPLE_SECONDS = 0.05


@dataclass(frozen=True)
class BenchmarkCase:
    id: str
    service: WorkspaceService
    context_id: str
    operation: str
    selector: str
    edge_kinds: tuple[str, ...] = ()
    source: str | None = None
    target_kind: str | None = None
    line: int | None = None
    limit: int = 50
    depth: int = 2
    query_coverage: bool = False


def _facts(case: BenchmarkCase, items: list[dict]) -> tuple[Fact, ...]:
    if case.operation == "definition":
        return tuple(sorted((item["qualified_name"], item["span"]["path"], str(item["span"]["start_line"]),
                             item["statement"] or "") for item in items if item["span"]))
    return tuple(sorted({(item["edge"]["kind"], item["source"]["qualified_name"], item["target"]["qualified_name"],
                          item["edge"]["span"]["path"], str(item["edge"]["span"]["start_line"]),
                          str(item["edge"]["span"]["start_column"]), str(item["edge"]["span"]["end_line"]),
                          str(item["edge"]["span"]["end_column"]))
                         for item in items if item["edge"]["kind"] in case.edge_kinds
                         and (case.source is None or item["source"]["qualified_name"] == case.source)
                         and (case.target_kind is None or item["target"]["kind"] == case.target_kind)
                         and item["edge"]["span"]
                         and (case.line is None or item["edge"]["span"]["start_line"] == case.line)}))


def run_case(case: BenchmarkCase, condition: str, run_id: str) -> BenchmarkRecord:
    started = time.monotonic()
    try:
        kwargs = {"context_id": case.context_id, "limit": case.limit}
        if case.operation in {"dependencies", "impact"}:
            kwargs["depth"] = case.depth
        if case.query_coverage:
            kwargs["concise"] = True
            if case.operation == "dependencies" and case.depth == 1 and len(case.edge_kinds) == 1:
                kwargs["edge_kind"] = case.edge_kinds[0]
        operations = {"definition": case.service.get_definition, "dependencies": case.service.get_dependencies,
                      "impact": case.service.analyse_impact, "references": case.service.get_references}
        response = operations[case.operation](case.selector, **kwargs)
        facts = _facts(case, response.items)
        status = "ok" if response.completeness in {"complete", "partial"} and response.stale is False else "incomplete"
        if not facts and response.completeness != "complete" and not (
            case.query_coverage and response.query_coverage and response.query_coverage.status == "complete"
        ):
            status = "incomplete"
        if any(d["code"] == "ambiguous_selector" or
               (d["code"] == "symbol_not_found" and case.operation != "definition")
               for d in response.diagnostics):
            status = "incomplete"
        if response.page_truncated or response.next_cursor:
            status = "truncated"
        elapsed = time.monotonic() - started
        return BenchmarkRecord(case.id, condition, run_id, status, facts, elapsed, coverage=response.completeness,
                               query_coverage=asdict(response.query_coverage) if response.query_coverage else None,
                               response_bytes=len(json.dumps(asdict(response)).encode()) if case.query_coverage else None)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return BenchmarkRecord(case.id, condition, run_id, "timeout", (), time.monotonic() - started, detail=str(exc))
    except (ValueError, KeyError, OSError, sqlite3.Error) as exc:
        return BenchmarkRecord(case.id, condition, run_id, "error", (), time.monotonic() - started, detail=str(exc))


def _write(path: Path, data: object) -> None:
    # A worker killed mid-write must leave its supervisor a readable result or no result.
    with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
    try:
        os.link(stream.name, path)
    finally:
        Path(stream.name).unlink()


def _diagnostics(status) -> dict:
    coverage = dict(status.context_coverage)
    return {"snapshot_id": status.snapshot_id, "completeness": status.completeness, "stale": status.stale,
            "contexts": {item["root_module"]: {"id": item["context_id"], "coverage": coverage[item["context_id"]]}
                         for item in status.items},
            "diagnostic_counts": Counter(d["code"] for d in status.diagnostics),
            "errors": [d for d in status.diagnostics if d["severity"] == "error"]}


def _baseline_evidence(service: WorkspaceService, target: str, snapshot_id: str) -> dict:
    """Use a real SANY job on the disposable copy before starting the edit timer."""
    job = service.submit_verification("sany", target, snapshot_id=snapshot_id).items[0]
    job_id = job["job_id"]
    deadline = time.monotonic() + service.config.execution_limits.timeout_seconds + 10
    while not job["result"]:
        if time.monotonic() >= deadline:
            cancellation = service.cancel_job(job_id)
            if not cancellation.items[0]["result"]:
                raise TimeoutError(f"SANY evidence timed out for {target}. Cancellation pending for job {job_id}")
            raise TimeoutError(f"SANY evidence timed out for {target}")
        time.sleep(0.05)
        job = service.get_job_status(job_id).items[0]
    return next(item for item in service.get_evidence(snapshot_id, target).items if item["job_id"] == job_id)


def _incremental(service: WorkspaceService, edit: dict, original: bytes, updated: bytes, baseline) -> dict:
    path = edit["path"]
    source = service.config.root / path
    if source.read_bytes() != original or original == updated:
        raise ValueError(f"Incremental edit does not match the baseline: {path}")
    prior, batches = service.store.read_generation(service.store.workspace_id)
    if prior.id != baseline.snapshot_id:
        raise ValueError("Incremental snapshot baseline differs from the published generation")
    contexts = {item["context_id"]: item["root_module"] for item in baseline.items}
    expected = edit["expected_consumers"]
    indexed = sorted(contexts[batch.context_id] for batch in batches if path in dict(batch.input_digests))
    evidence = _baseline_evidence(service, path, prior.id)
    source.write_bytes(updated)
    try:
        analysed = []
        reused = []

        def progress(message: str, _done: int, _total: int) -> None:
            if message.startswith("Analysing models/"):
                analysed.append(message.removeprefix("Analysing "))
            elif message.startswith("Reusing "):
                reused.append(message.removeprefix("Reusing "))

        started = time.monotonic()
        snapshot = service.index.refresh(service.config, progress=progress)
        seconds = time.monotonic() - started
        current = service.workspace_status()
        historical = service.workspace_status(baseline.snapshot_id)
        context_id = next(identifier for identifier, module in contexts.items() if module == path)
        check = service.get_definition(edit["selector"], context_id=context_id)
        old = service.get_definition(edit["selector"], context_id=context_id, snapshot_id=prior.id)
        historical_evidence = service.get_evidence(prior.id, path).items[0]
        return {"source": path, "before_sha256": dict(prior.source_digests)[path],
                "after_sha256": dict(snapshot.source_digests)[path], "seconds": seconds,
                "expected_consumers": expected, "indexed_consumers": indexed,
                "reanalysed": sorted(analysed), "reused": sorted(reused),
                "before_snapshot": baseline.snapshot_id, "after_snapshot": current.snapshot_id,
                "historical_stale": historical.stale, "current_lookup": check.items,
                "evidence": {"job_id": evidence["job_id"], "outcome": evidence["outcome"],
                             "before": evidence["freshness"], "after": historical_evidence["freshness"]},
                "coverage": _diagnostics(current),
                "historical_lookup": old.items,
                "passed": (sorted(analysed) == indexed == expected
                           and evidence["outcome"] == "passed" and evidence["freshness"] == "current"
                           and historical_evidence["job_id"] == evidence["job_id"]
                           and historical_evidence["freshness"] == "stale"
                           and len(analysed) + len(reused) == len(contexts)
                           and snapshot.id != baseline.snapshot_id and historical.stale is True
                           and check.snapshot_id == snapshot.id and len(check.items) == 1
                           and len(old.items) == 1 and old.stale is True
                           and edit["before"] in old.items[0]["statement"]
                           and edit["after"] in check.items[0]["statement"]
                           and current.completeness == baseline.completeness
                           and not any(d["severity"] == "error" for d in current.diagnostics))}
    finally:
        source.write_bytes(original)
        if source.read_bytes() != original:
            raise ValueError(f"Failed to restore {path}")


def _worker(spec: dict) -> dict:
    state = Path(spec["state"])
    root = Path(spec["root"]).resolve(strict=True)
    if state.resolve().is_relative_to(root):
        raise ValueError("State directory must be outside the source checkout")
    state.mkdir()
    manifest = prepare_corpus(root, spec["revision"])
    jar, tlaps = Path(spec["jar"]), Path(spec["tlaps"])
    validate_tools(manifest, jar, tlaps)
    library = state / "library"
    library.mkdir()
    staged_tlaps = library / "TLAPS.tla"
    staged_tlaps.write_bytes(tlaps.read_bytes())
    validate_tools(manifest, jar, staged_tlaps)
    suite = next(suite for suite in manifest.suites if suite.name == spec["suite"])
    edit = spec.get("edit")
    if edit and (suite.name != "interaction" or edit not in read_json(TASKS / "navigation.json")["incremental_edits"]):
        raise ValueError("Only frozen interaction edits may be applied")
    workspace = root
    if edit:
        workspace = state / "workspace"
        shutil.copytree(root / "models", workspace / "models")
        for path, expected in manifest.inputs:
            if path.startswith("models/") and digest(workspace / path) != expected:
                raise ValueError(f"Copied corpus input changed: {path}")
    config = suite_config(workspace, suite, state / "index", Path(spec["java"]), jar, library,
                          ExecutionLimits(True, spec["module_timeout"], 1 if edit else spec["workers"],
                                          spec.get("retry_heap_mib") or spec["java_heap_mib"]))
    if spec.get("sany_helper"):
        helper = Path(spec["sany_helper"])
        if digest(helper) != spec["sany_helper_sha256"]:
            raise ValueError("SANY graph helper digest mismatch")
        config = replace(config, toolchain=replace(config.toolchain, sany_helper=helper))
    if spec.get("probe"):
        # A separate S04 measurement keeps the import closure but indexes only its oracle root.
        if edit or suite.name != "composition":
            raise ValueError("The composition probe only supports the unmodified S04 workload")
        paths = {case["root_module"] for case in read_json(TASKS / "navigation.json")["cases"]
                 if case["suite"] == suite.name}
        if len(paths) != 1 or not paths <= set(suite.roots):
            raise ValueError("Expected one inventoried S04 probe root")
        path = paths.pop()
        workspace = state / "workspace"
        (workspace / path).parent.mkdir(parents=True)
        shutil.copyfile(root / path, workspace / path)
        if digest(workspace / path) != dict(manifest.inputs)[path]:
            raise ValueError("Probe source changed")
        config = replace(config, root=workspace, module_search_paths=(root / "models/composition",
                         *(root / library_path for library_path in config.module_search_paths)))
        suite = replace(suite, roots=(path,))
    service = WorkspaceService(config)
    service.index.processes = spec.get("processes", False)
    if spec.get("retry_heap_mib"):
        service.index.oom_retry = service.index.analyzer
        service.index.analyzer = SanyAdapter(config, heap_mib=spec["java_heap_mib"])
    profile_dir = None
    if spec.get("profile") and not edit:
        profile_dir = state / "profile"
        profile_dir.mkdir()
        service.store.profile_dir = profile_dir
        service.index.analyzer = SanyAdapter(config, profile_dir=profile_dir)
    started = time.monotonic()
    milestones = {}
    retried = []

    def progress(message: str, completed: int, total: int) -> None:
        if profile_dir is not None:
            milestones.setdefault(message.split(" ", 1)[0], time.monotonic() - started)
        if message.startswith("Retrying OOM "):
            retried.append(message.removeprefix("Retrying OOM "))
        print(f"{time.monotonic() - started:.2f}s {completed}/{total} {message}", flush=True)

    status = service.refresh_index(progress=progress)
    build = time.monotonic() - started
    result = {"build_seconds": build, "coverage": _diagnostics(status), "oom_retries": retried,
              "database_bytes": sum(p.stat().st_size for p in service.store.state_dir.glob("*.sqlite3*")),
              "workspace_config": asdict(config), "run": spec}
    result["coverage"]["missing_roots"] = sorted(set(suite.roots) - result["coverage"]["contexts"].keys())
    _write(state / "build.json", _json_paths(result))
    if edit:
        path = edit["path"]
        original = (workspace / path).read_bytes()
        before, after = edit["before"].encode(), edit["after"].encode()
        if original.count(before) != 1:
            raise ValueError(f"Incremental edit anchor must occur once: {path}")
        result["incremental"] = _incremental(service, edit, original, original.replace(before, after), status)
    if spec["warm_queries"]:
        definitions = read_json(TASKS / "navigation.json")
        oracle = read_json(ORACLE)
        contexts = {item["root_module"]: item["context_id"] for item in status.items}
        cases = []
        for definition in definitions["cases"]:
            if definition["suite"] != suite.name:
                continue
            fields = {key: value for key, value in definition.items() if key not in {"suite", "root_module"}}
            cases.append(BenchmarkCase(service=service, context_id=contexts[definition["root_module"]],
                                       query_coverage=spec.get("query_coverage", False), **fields))
        if not cases:
            raise ValueError(f"No navigation cases for {suite.name}")
        for case in cases:
            run_case(case, "system", "warmup")
        records = [run_case(cases[index % len(cases)], "system", f'{spec["run_id"]}-{index}')
                   for index in range(spec["warm_queries"])]
        scores = {}
        for record in records:
            scores.setdefault(record.case_id, []).append(asdict(score(record, _oracle_entry(
                oracle[record.case_id]))))
        samples = sorted(record.elapsed_seconds for record in records)
        result.update(records=[asdict(record) for record in records],
                      scores=scores,
                      query_p95_seconds=samples[math.ceil(0.95 * len(samples)) - 1])
        if spec.get("query_coverage"):
            result["query_checks"] = _check_queries(records, service, contexts, suite.name,
                                                    probe=spec.get("probe", False))
    prepare_corpus(root, spec["revision"])
    validate_tools(manifest, jar, staged_tlaps)
    if profile_dir is not None:
        result["profile"] = profile_build(service.store, status.snapshot_id, profile_dir, milestones)
        if spec["warm_queries"] and spec.get("query_coverage"):
            defaults = [replace(case, query_coverage=False) for case in cases]
            for case in defaults:
                run_case(case, "default", "warmup")
            times = sorted(run_case(defaults[i % len(defaults)], "default", str(i)).elapsed_seconds
                           for i in range(spec["warm_queries"]))
            result["profile"]["default_p95_seconds"] = times[math.ceil(0.95 * len(times)) - 1]
    if spec.get("coverage_audit"):
        result["coverage_audit"] = audit(service.store, status.snapshot_id)
    return _json_paths(result)


def _check_queries(records: list[BenchmarkRecord], service: WorkspaceService, contexts: dict, suite: str,
                   *, probe: bool = False) -> dict:
    """Score coverage claims separately from the frozen source facts, outside query timers."""
    oracle = read_json(QUERY_ORACLE)
    cases = {}
    failures = []
    false_complete = unnecessary_warnings = 0
    for record in records:
        case = record.case_id
        expected = oracle["exceptions"].get(case, oracle["default_status"])
        summary = record.query_coverage or {}
        observed = summary.get("status")
        required = oracle.get("required_reasons", {}).get(case, [])
        if (observed != expected or (observed == "partial" and not summary.get("reasons"))
                or not set(required).issubset(summary.get("reasons", []))):
            failures.append(record.run_id)
            false_complete += observed == "complete"
            unnecessary_warnings += expected == "complete" and observed == "partial"
        cases[case] = {"expected": expected, "observed": observed, "reasons": summary.get("reasons", [])}
    probes = {}
    for check in oracle["reverse"]:
        if check["suite"] != suite:
            continue
        result = service.get_references(check["selector"], context_id=contexts[check["root"]], concise=True)
        summary = result.query_coverage
        passed = (summary is not None and summary.status == check["status"]
                  and ("reason" not in check or check["reason"] in summary.reasons)
                  and ("empty" not in check or (not result.items) == check["empty"]))
        probes[check["selector"]] = {"passed": passed, "coverage": asdict(summary) if summary else None,
                                     "matches": len(result.items)}
    if suite in {"composition", "communication"}:
        with service.store.open_query(service.workspace_status().snapshot_id) as reader:
            for module, line, target in oracle["selectors"] if suite == "communication" else ():
                path = f"models/communication/{module}.tla"
                context = contexts[path]
                matches = [edge for symbol in reader.lookup(target, context) if symbol.qualified_name == target
                           for edge in reader.adjacent(context, symbol.id, "reverse")
                           if edge.span and edge.span.path == path and edge.span.start_line == line
                           and edge.kind == "references" and edge.span_kind == "token" and edge.application_span]
                source = (service.config.root / path).read_text().splitlines()[line - 1]
                tokens = [source[e.span.start_column - 1:e.span.end_column - 1] for e in matches]
                probes[target] = {"passed": tokens == [target.split("!")[-1]], "tokens": tokens}
            # The S04 probe indexes only its own root. The nested instance
            # checks require three other roots in a full composition run.
            for module, outer in oracle["paths"] if suite == "composition" and not probe else ():
                context = contexts[f"models/composition/{module}.tla"]
                name = f"{module}!{outer}!EO!Winner"
                matches = reader.lookup(name, context)
                sites = []
                if len(matches) == 1 and matches[0].origin_id:
                    symbol = matches[0]
                    symbols = reader.symbols(context, {*symbol.instance_path, symbol.origin_id})
                    sites = [symbols[site].name for site in symbol.instance_path]
                    sites.append(symbols[symbol.origin_id].qualified_name)
                probes[name] = {"passed": sites == [outer, "EO", "CommunicationOrder!Winner"], "path": sites}
    sizes = [r.response_bytes for r in records if r.response_bytes is not None]
    return {"passed": not failures and all(p["passed"] for p in probes.values()), "cases": cases,
            "probes": probes, "failures": failures, "false_complete": false_complete,
            "unnecessary_warnings": unnecessary_warnings, "median_response_bytes": median(sizes) if sizes else None,
            "max_response_bytes": max(sizes, default=None)}


def _oracle_entry(data: dict) -> OracleEntry:
    return OracleEntry(tuple(map(tuple, data["required"])), tuple(map(tuple, data.get("forbidden", ()))),
                       data.get("exact", True))


def _json_paths(data):
    return json.loads(json.dumps(data, default=str))


def _group_rss(group: int) -> int:
    total = 0
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            stats = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            if int(stats[2]) == group:
                total += max(0, int(stats[21])) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            continue
    return total


def _measure(spec: dict, output: Path, timeout: int) -> dict:
    run = spec["run_id"]
    request, response = output / f"{run}.request.json", output / f"{run}.response.json"
    _write(request, spec)
    started = time.monotonic()
    peak = 0
    phase_peaks = {"build_and_setup": 0, "after_build": 0}
    state = Path(spec["state"])
    status = "ok"
    with (output / f"{run}.log").open("x", encoding="utf-8") as log:
        process = subprocess.Popen([sys.executable, "-m", "benchmarks.runner", "_worker",
                                    str(request), str(response)], stdout=log, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            while process.poll() is None:
                rss = _group_rss(process.pid)
                peak = max(peak, rss)
                phase = "after_build" if (state / "build.json").exists() else "build_and_setup"
                phase_peaks[phase] = max(phase_peaks[phase], rss)
                if time.monotonic() - started >= timeout:
                    status = "timeout"
                    break
                time.sleep(SAMPLE_SECONDS)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    if status == "ok" and (process.returncode or not response.is_file()):
        status = "error"
    record = {"schema_version": 1, "status": status, "exit_code": process.returncode, "run": spec,
              "process_seconds": time.monotonic() - started, "peak_process_tree_rss_bytes": peak,
              "phase_peak_rss_bytes": phase_peaks, "result": read_json(response) if response.is_file() else None,
              "completed_build": read_json(state / "build.json") if (state / "build.json").is_file() else None}
    _write(output / f"{run}.json", record)
    if state.is_dir() and state.parent == output and state.name == f"{run}.state":
        shutil.rmtree(state)
    return record


def _validate_workload(suites: list[str]) -> None:
    cases = read_json(TASKS / "navigation.json")["cases"]
    oracle = read_json(ORACLE)
    ids = [case["id"] for case in cases]
    if len(set(ids)) != len(ids) or set(ids) - oracle.keys():
        raise ValueError("Navigation case IDs must be unique and have frozen oracle entries")
    for suite in suites:
        count = sum(case["suite"] == suite for case in cases)
        if not 1 <= count <= 100:
            raise ValueError(f"Expected between 1 and 100 navigation cases for {suite}")


def _passed(result: dict) -> bool:
    coverage = result["coverage"]
    return (result.get("query_checks", {}).get("passed", True)
            and coverage["stale"] is False and not coverage["errors"] and not coverage["missing_roots"]
            and all(context["coverage"] != "unavailable" for context in coverage["contexts"].values())
            and all(item["status"] == "ok" for item in result["records"])
            and all(sample["passed"] for samples in result["scores"].values() for sample in samples))


def _summarize_run(record: dict, passed: bool) -> dict:
    result = record["result"]
    coverage = result["coverage"]
    counts = Counter(context["coverage"] for context in coverage["contexts"].values())
    # Repeated timings do not add independent facts to the graph oracle.
    scores = [samples[0] for samples in result["scores"].values()]
    tp = sum(item["true_positives"] for item in scores)
    fp = sum(item["false_positives"] for item in scores)
    fn = sum(item["false_negatives"] for item in scores)
    return {
        "run_id": record["run"]["run_id"], "status": record["status"], "passed": passed,
        "peak_rss_bytes": record["peak_process_tree_rss_bytes"], "database_bytes": result["database_bytes"],
        "context_counts": counts, "diagnostic_counts": coverage["diagnostic_counts"],
        "oracle": {"true_positives": tp, "false_positives": fp, "false_negatives": fn,
                   "precision": tp / (tp + fp) if tp + fp else None, "recall": tp / (tp + fn) if tp + fn else None},
    }


def _summarize_incremental(record: dict) -> dict:
    summary = {"status": record["status"], "passed": False, "process_seconds": record["process_seconds"],
               "process_peak_rss_bytes": record["peak_process_tree_rss_bytes"]}
    if record["completed_build"]:
        summary["baseline_seconds"] = record["completed_build"]["build_seconds"]
        summary["peak_rss_bytes"] = record["phase_peak_rss_bytes"]["after_build"] or None
    if record["result"]:
        edit = record["result"]["incremental"]
        summary.update(seconds=edit["seconds"], passed=edit["passed"], evidence=edit["evidence"],
                       reanalysed=len(edit["reanalysed"]), reused=len(edit["reused"]))
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--java", type=Path, required=True)
    parser.add_argument("--sany-helper", type=Path, help="Use the direct SANY graph helper JAR")
    parser.add_argument("--jar", type=Path, required=True)
    parser.add_argument("--tlaps", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suites", nargs="+", default=read_json(CORPUS)["suites"][:6])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--coverage-audit", action="store_true",
                        help="Count locations and bindings after the first timed session of each suite")
    parser.add_argument("--profile", action="store_true",
                        help="Time graph phases and count distinct imported bodies outside the query timers")
    parser.add_argument("--query-coverage", action="store_true",
                        help="Check the concise navigation responses against the query coverage oracle")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--incremental-only", action="store_true", help="Run just the two disposable interaction edits")
    modes.add_argument("--composition-probe", action="store_true", help="Measure the single S04 root separately")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--processes", action="store_true", help="Use isolated Python analysis workers")
    parser.add_argument("--java-heap-mib", type=int, default=1024)
    parser.add_argument("--retry-heap-mib", type=int, help="Retry failed Java heap allocations serially once")
    parser.add_argument("--module-timeout", type=int, default=120)
    parser.add_argument("--run-timeout", type=int, default=1200)
    args = parser.parse_args()
    revision = read_json(CORPUS)["revision"]
    root, java, jar, tlaps = (path.resolve(strict=True) for path in (args.root, args.java, args.jar, args.tlaps))
    output = args.output.resolve()
    if output.is_relative_to(root):
        parser.error("Use an output directory outside the corpus checkout")
    if min(args.runs, args.workers, args.java_heap_mib, args.module_timeout, args.run_timeout) < 1:
        parser.error("Run counts, limits and worker counts must be positive")
    if args.retry_heap_mib is not None and args.retry_heap_mib <= args.java_heap_mib:
        parser.error("The retry heap must exceed the initial Java heap")
    manifest = prepare_corpus(root, revision)
    validate_tools(manifest, jar, tlaps)
    if len(set(args.suites)) != len(args.suites) or not set(args.suites) <= {s.name for s in manifest.suites}:
        parser.error("Choose distinct supported suites")
    if args.incremental_only:
        args.suites = ["interaction"]
    if args.composition_probe:
        args.suites = ["composition"]
    _validate_workload(args.suites)
    if args.profile and (not args.sany_helper or args.retry_heap_mib):
        parser.error("Profiling requires the graph helper and a fixed heap")
    if args.query_coverage and not args.sany_helper:
        parser.error("Query coverage checks require a version 3 or newer SANY helper")
    output.mkdir()
    replay = {"schema_version": 1, "corpus": asdict(manifest), "corpus_sha256": manifest_digest(manifest.inputs),
              "root": str(root), "java": str(java), "java_sha256": digest(java),
              "java_version": subprocess.run([java, "-version"], capture_output=True, text=True, timeout=15,
                                             check=True).stderr.strip(), "python": sys.version,
              "platform": platform.platform(), "processor": platform.processor(),
              "cpu_model": next((line.partition(":")[2].strip() for line in Path("/proc/cpuinfo").read_text()
                                 .splitlines() if line.startswith("model name")), None),
              "packages": {name: version(name) for name in ("tla-mcp", "mcp", "tqdm")},
              "affinity": sorted(os.sched_getaffinity(0)), "memory": Path("/proc/meminfo").read_text().splitlines()[0],
              "workloads": {p.name: digest(p) for p in (TASKS / "navigation.json", ORACLE)},
              "run_timeout": args.run_timeout, "runs": args.runs, "suites": args.suites,
              "incremental_only": args.incremental_only, "composition_probe": args.composition_probe,
              "coverage_audit": args.coverage_audit, "profile": args.profile,
              "query_coverage": args.query_coverage,
              "instrument": {"clock": "time.monotonic", "rss": "Linux process group /proc stat",
                             "sample_seconds": SAMPLE_SECONDS, "p95": "nearest rank"},
              "benchmark_code": {p.relative_to(REPO).as_posix(): digest(p) for p in
                                 (*REPO.joinpath("src/tla_mcp").rglob("*.py"),
                                  *REPO.joinpath("benchmarks").rglob("*.py"), REPO / "uv.lock")}}
    if args.query_coverage:
        replay["workloads"][QUERY_ORACLE.name] = digest(QUERY_ORACLE)
    helper_settings = {}
    if args.sany_helper:
        replay["corpus"]["capabilities"] = ("SANY graph navigation", *manifest.capabilities[1:])
        helper = args.sany_helper.resolve(strict=True)
        helper_settings = {"sany_helper": str(helper), "sany_helper_sha256": digest(helper)}
        replay.update(helper_settings)
        replay["benchmark_code"]["tools/SanyGraph.java"] = digest(REPO / "tools/SanyGraph.java")
    _write(output / "manifest.json", replay)
    summaries = {}
    failed = False
    run_settings = {
        **helper_settings, "profile": args.profile,
        "revision": revision, "root": str(root), "java": str(java), "jar": str(jar), "tlaps": str(tlaps),
        "workers": args.workers, "java_heap_mib": args.java_heap_mib, "module_timeout": args.module_timeout,
        "run_timeout": args.run_timeout, "processes": args.processes, "retry_heap_mib": args.retry_heap_mib,
    }
    suite_workloads = () if args.incremental_only else args.suites
    for suite in suite_workloads:
        builds = []
        warm_p95 = []
        reports = []
        for index in range(1, args.runs + 1):
            run_id = f"{suite}-probe-{index}" if args.composition_probe else f"{suite}-{index}"
            spec = {**run_settings, "suite": suite, "run_id": run_id, "state": str(output / f"{run_id}.state"),
                    "warm_queries": 100, "probe": args.composition_probe,
                    "coverage_audit": args.coverage_audit and index == 1, "query_coverage": args.query_coverage}
            record = _measure(spec, output, args.run_timeout)
            print(f"{run_id}: {record['status']} in {record['process_seconds']:.2f}s", flush=True)
            result = record["result"]
            if result:
                builds.append(result["build_seconds"])
                if "query_p95_seconds" in result:
                    warm_p95.append(result["query_p95_seconds"])
                passed = _passed(result)
                failed |= not passed
                reports.append(_summarize_run(record, passed))
            else:
                failed = True
                reports.append({"run_id": run_id, "status": record["status"], "passed": False,
                                "process_seconds": record["process_seconds"],
                                "peak_rss_bytes": record["peak_process_tree_rss_bytes"]})
        key = "composition-probe" if args.composition_probe else suite
        summaries[key] = {"build_seconds": builds, "median_build_seconds": median(builds) if builds else None,
                            "build_range_seconds": [min(builds), max(builds)] if builds else None,
                            "warm_session_p95_seconds": warm_p95, "runs": reports}
    if "interaction" in args.suites:
        for edit in read_json(TASKS / "navigation.json")["incremental_edits"]:
            run_id = edit["id"]
            spec = {**run_settings, "suite": "interaction", "run_id": run_id,
                    "state": str(output / f"{run_id}.state"), "workers": 1, "warm_queries": 0, "edit": edit}
            record = _measure(spec, output, args.run_timeout)
            print(f"{run_id}: {record['status']} in {record['process_seconds']:.2f}s", flush=True)
            summaries[run_id] = _summarize_incremental(record)
            failed |= not summaries[run_id]["passed"]
    _write(output / "summary.json", summaries)
    return int(failed)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "_worker":
        _write(Path(sys.argv[3]), _worker(read_json(Path(sys.argv[2]))))
    else:
        raise SystemExit(_main())
