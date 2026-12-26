"""Task 7 regression tests for corpus provenance and benchmark accounting."""

import json
import os
import shutil
import subprocess
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchmarks import pilot, report, runner, verification
from benchmarks.score import BenchmarkRecord, OracleEntry, paired_metrics, score
from benchmarks.slytheros import adapter
from tla_mcp.main import Response


def test_graph_oracle_and_failed_sessions():
    record = BenchmarkRecord("citation", "A", "A-1", "ok", (("cites", "M!Fact"),), 1.0, 10)
    expected = OracleEntry((("cites", "M!Fact"),))
    assert score(record, expected).passed
    wrong = replace(record, facts=(("expands", "M!Fact"),))
    assert score(wrong, expected).false_positives == 1
    assert score(wrong, expected).false_negatives == 1
    assert score(record, OracleEntry(())).false_positives == 1
    assert score(replace(record, facts=()), OracleEntry(())).passed
    assert not score(replace(record, status="timeout"), expected).passed


def test_pairs_do_not_mix_sessions():
    a = BenchmarkRecord("task", "A", "a", "ok", (), 2.0, 20, pair_id="one")
    b = BenchmarkRecord("task", "B", "b", "ok", (), 1.0, 10, pair_id="two")
    expected = {"task": OracleEntry(())}
    assert paired_metrics([a, b], expected)["matched_successes"] == 0
    metrics = paired_metrics([a, replace(b, pair_id="one")], expected)
    assert metrics["matched_successes"] == 1
    assert metrics["median_token_reduction"] == 0.5


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "corpus"
    root.mkdir()
    jar = tmp_path / "tla2tools.jar"
    library = tmp_path / "TLAPS.tla"
    if os.environ.get("TLA_MCP_JAR"):
        shutil.copyfile(os.environ["TLA_MCP_JAR"], jar)
    else:
        jar.write_bytes(b"fixture jar")
    library.write_text("---- MODULE TLAPS ----\n====\n")
    for suite, module, imports, dependencies in (
        ("base", "Base", [], []), ("product", "Root", ["Base"], ["base"])
    ):
        folder = root / "models" / suite
        folder.mkdir(parents=True)
        inventory = {"modules": {module: {"file": f"{module}.tla", "imports": imports}},
                     "cases": [{"id": "parse", "kind": "parse", "expect": "pass"}],
                     "dependencies": dependencies}
        (folder / "inventory.json").write_text(json.dumps(inventory))
        body = "EXTENDS Base\nUse == Value" if imports else "Value == TRUE"
        (folder / f"{module}.tla").write_text(f"---- MODULE {module} ----\n{body}\n====\n")
    for name in adapter.POLICY:
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("{}")
    lock = {"formal": {"prebuilt": {"archives": {"tla2tools.jar": {"sha256": adapter.digest(jar)}}}}}
    (root / adapter.POLICY[0]).write_text(json.dumps(lock))

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "test corpus")
    revision = git("rev-parse", "HEAD")
    paths = sorted(git("ls-files").splitlines())
    inputs = tuple((path, adapter.digest(root / path)) for path in paths)
    config = {"revision": revision, "inputs_sha256": adapter.manifest_digest(inputs),
              "suites": ["product", "base"], "tlaps_sha256": adapter.digest(library)}
    fixture = tmp_path / "corpus.json"
    fixture.write_text(json.dumps(config))
    monkeypatch.setattr(adapter, "CORPUS", fixture)
    return root, revision, jar, library


def test_replay_manifest_is_immutable_and_suite_aware(checkout, tmp_path):
    root, revision, jar, library = checkout
    manifest = adapter.prepare_corpus(root, revision)
    assert manifest == adapter.prepare_corpus(root, revision)
    assert manifest.inputs == tuple(sorted(manifest.inputs))
    assert manifest.suites[0].search_suites == ("base",)
    assert manifest.suites[1].search_suites == ()
    adapter.validate_tools(manifest, jar, library)
    config = adapter.suite_config(root, manifest.suites[0], tmp_path / "state", Path("/usr/bin/java"),
                                  jar, library.parent, runner.ExecutionLimits(True))
    assert config.source_roots == (Path("models/product"),)
    assert config.module_search_paths == (Path("models/base"), library.parent)
    saved = runner._json_paths(asdict(manifest))
    assert saved["revision"] == revision and saved["jar_sha256"] == adapter.digest(jar)
    assert saved["inputs"] == [list(pair) for pair in manifest.inputs]


def test_reject_wrong_revision_and_dirty_inputs(checkout):
    root, revision, _, _ = checkout
    with pytest.raises(ValueError, match="revision"):
        adapter.prepare_corpus(root, "0" * 40)
    path = root / "models/base/Base.tla"
    original = path.read_bytes()
    path.write_text("changed")
    with pytest.raises(ValueError, match="Dirty"):
        adapter.prepare_corpus(root, revision)
    path.write_bytes(original)
    (root / "models/product/Unexpected.tla").write_text("extra input")
    with pytest.raises(ValueError, match="Dirty"):
        adapter.prepare_corpus(root, revision)


@pytest.mark.parametrize("index", [2, 3])
def test_bad_tool_digest(checkout, index):
    root, revision, jar, library = checkout
    manifest = adapter.prepare_corpus(root, revision)
    checkout[index].write_bytes(b"wrong")
    with pytest.raises(ValueError, match="Mismatched"):
        adapter.validate_tools(manifest, jar, library)


def test_failed_queries_are_retained():
    service = Mock()
    case = runner.BenchmarkCase("case", service, "context", "definition", "M!Fact")
    service.get_definition.side_effect = TimeoutError("deadline")
    record = runner.run_case(case, "system", "session")
    assert record.status == "timeout" and record.detail == "deadline" and record.run_id == "session"
    service.get_definition.side_effect = None
    service.get_definition.return_value = Response(
        "snapshot", "workspace", "snapshot", "partial", items=[])
    record = runner.run_case(case, "system", "session-2")
    assert record.status == "incomplete"
    assert not score(record, OracleEntry(())).passed


def test_pilot_counts_failures_and_excludes_unmatched_sessions():
    data = {"pilot_id": "trial", "revision": adapter.read_json(pilot.PILOT)["revision"],
            "pilot_sha256": adapter.digest(pilot.PILOT), "oracle_sha256": adapter.digest(runner.ORACLE),
            "model": "fixture", "reasoning": "fixed", "harness": "test", "permissions": ["read"],
            "toolchain": "fixture", "budget_approval": "fixture", "session_budget": {
                "seconds": 60, "cost": 1, "tokens": 1000}, "sessions": []}
    oracle = adapter.read_json(runner.ORACLE)
    assert len(pilot.schedule()) == 12
    for index, (case_id, condition) in enumerate(pilot.schedule()):
        data["sessions"].append({"case_id": case_id, "condition": condition, "session_id": str(index),
                                 "workspace_id": str(index), "input_tokens": 10, "output_tokens": 5,
                                 "elapsed_seconds": 2, "cost": 0.1, "tool_calls": [], "warmup_seconds": 0,
                                 "status": "ok", "facts": oracle[case_id]["required"]})
    data["sessions"][0]["status"] = "timeout"
    data["sessions"][2]["facts"] = [["wrong answer"]]
    report = pilot.score_sessions(data)
    assert report["complete"]
    assert report["metrics"]["matched_successes"] == 4
    assert report["metrics"]["excluded_pairs"] == 2
    assert report["metrics"]["conditions"]["A"]["recorded_tokens"] == 90
    assert report["results"][2]["session"]["facts"] == [["wrong answer"]]
    assert not report["results"][2]["score"]["passed"]
    data["sessions"][1]["workspace_id"] = "0"
    with pytest.raises(ValueError, match="fresh workspace"):
        pilot.score_sessions(data)


def test_real_corpus_inputs_and_oracle():
    root = os.environ.get("TLA_MCP_BENCHMARK_ROOT")
    if not root:
        if os.environ.get("TLA_MCP_REQUIRE_BENCHMARK") == "1":
            pytest.fail("Set TLA_MCP_BENCHMARK_ROOT to the pinned SlytherOS checkout")
        pytest.skip("Set TLA_MCP_BENCHMARK_ROOT for the pinned corpus")
    config = adapter.read_json(adapter.CORPUS)
    manifest = adapter.prepare_corpus(Path(root), config["revision"])
    assert [len(s.roots) for s in manifest.suites] == [36, 380, 161, 55, 90, 15, 32]
    assert len(manifest.experimental_roots) == 91
    assert manifest.suites[1].search_suites == ("communication", "lifecycle", "synchronization")
    project = adapter.load_project(Path(root))
    selections = verification.selections(project)
    assert {suite: len(cases) for suite, cases in selections.items()} == {"tooling": 7, "interaction": 2}
    assert {case["id"] for cases in selections.values() for case in cases} == {f"V{i:02}" for i in range(1, 8)}
    oracle = adapter.read_json(runner.ORACLE)
    for case in adapter.read_json(runner.TASKS / "navigation.json")["cases"]:
        entry = oracle[case["id"]]
        for fact in entry["required"]:
            if case["operation"] == "definition":
                assert fact[3] in (Path(root) / fact[1]).read_text()
            else:
                _, _, target, path, line, column, end_line, end_column = fact
                assert line == end_line
                text = (Path(root) / path).read_text().splitlines()[int(line) - 1]
                assert text[int(column) - 1:int(end_column) - 1] == target.split("!")[-1]


def test_replay_index_and_query_from_record(checkout, tmp_path, monkeypatch, sany_helper):
    java = shutil.which(os.environ.get("TLA_MCP_JAVA", "java"))
    if not java or not os.environ.get("TLA_MCP_JAR"):
        pytest.skip("Set TLA_MCP_JAR and provide Java for a live replay")
    root, revision, jar, library = checkout
    monkeypatch.setattr(runner, "TASKS", tmp_path)
    monkeypatch.setattr(runner, "ORACLE", tmp_path / "oracle.json")
    cases = [{"id": "test", "suite": "product", "root_module": "models/product/Root.tla",
              "operation": "definition", "selector": "Base!Value"}]
    (tmp_path / "navigation.json").write_text(json.dumps({"cases": cases}))
    expected = {"test": {"required": [["Base!Value", "models/base/Base.tla", "2", "Value == TRUE"]]}}
    runner.ORACLE.write_text(json.dumps(expected))
    spec = {"revision": revision, "root": str(root), "java": java, "jar": str(jar), "tlaps": str(library),
            "suite": "product", "run_id": "cold", "state": str(tmp_path / "cold"), "workers": 1,
            "java_heap_mib": 512, "module_timeout": 30, "warm_queries": 2, "coverage_audit": True}
    if sany_helper:
        spec.update(sany_helper=str(sany_helper), sany_helper_sha256=adapter.digest(sany_helper))
        with pytest.raises(ValueError, match="helper digest mismatch"):
            runner._worker({**spec, "sany_helper_sha256": "wrong", "state": str(tmp_path / "bad")})
    result = runner._worker(spec)
    assert runner._passed(result)
    audit = result["coverage_audit"]
    assert audit["contexts"]["models/product/Root.tla"]["bindings"] == "complete"
    assert any(group["kind"] == "references" and group["precision"] == "token" for group in audit["groups"])
    assert result["database_bytes"] > 0 and result["query_p95_seconds"] > 0
    replay = runner._worker({**result["run"], "run_id": "replay", "state": str(tmp_path / "replay")})
    assert replay["scores"] == result["scores"]
    assert replay["records"][0]["facts"] == result["records"][0]["facts"]
    assert replay["coverage"]["snapshot_id"] != result["coverage"]["snapshot_id"]


def test_workload_rejects_missing_oracle(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "ORACLE", tmp_path / "oracle.json")
    runner.ORACLE.write_text("{}")
    with pytest.raises(ValueError, match="frozen oracle"):
        runner._validate_workload(["interaction"])


def test_failed_session_does_not_contribute_to_reduction():
    a = BenchmarkRecord("test", "A", "A1", "ok", (), 5.0, 100, pair_id="test")
    b = BenchmarkRecord("test", "B", "B1", "timeout", (), 1.0, 10, pair_id="test")
    metrics = paired_metrics([a, b], {"test": OracleEntry(())})
    assert metrics["conditions"]["B"]["completion_rate"] == 0
    assert metrics["conditions"]["B"]["recorded_tokens"] == 10
    assert metrics["median_token_reduction"] is None and metrics["median_time_reduction"] is None
    with pytest.raises(ValueError, match="Duplicate condition"):
        paired_metrics([a, replace(a, run_id="A2")], {"test": OracleEntry(())})


def test_filtered_partial_graph_cannot_prove_absence():
    service = Mock()
    case = runner.BenchmarkCase("negative", service, "context", "dependencies", "M!Fact", ("cites",))
    service.get_dependencies.return_value = Response(
        "snapshot", "workspace", "snapshot", "partial", items=[{"edge": {"kind": "references"}}])
    record = runner.run_case(case, "system", "session")
    assert record.status == "incomplete"
    assert not score(record, OracleEntry(())).passed
    service.get_dependencies.return_value.completeness = "complete"
    assert score(runner.run_case(case, "system", "session-2"), OracleEntry(())).passed


def test_missing_graph_selector_is_not_a_negative_result():
    service = Mock()
    case = runner.BenchmarkCase("negative", service, "context", "dependencies", "M!Missing", ("cites",))
    service.get_dependencies.return_value = Response(
        "snapshot", "workspace", "snapshot", "complete", diagnostics=[{"code": "symbol_not_found"}])
    assert not score(runner.run_case(case, "system", "session"), OracleEntry(())).passed


def test_incremental_timeout_keeps_summary_and_completed_baseline():
    record = {"status": "timeout", "result": None, "process_seconds": 12.0,
              "completed_build": {"build_seconds": 9.0},
              "peak_process_tree_rss_bytes": 200,
              "phase_peak_rss_bytes": {"build_and_setup": 100, "after_build": 200}}
    summary = runner._summarize_incremental(record)
    assert summary["status"] == "timeout" and not summary["passed"]
    assert summary["baseline_seconds"] == 9.0
    assert summary["peak_rss_bytes"] == 200
    assert "seconds" not in summary
    early = runner._summarize_incremental({**record, "completed_build": None})
    assert early["status"] == "timeout" and early["process_peak_rss_bytes"] == 200
    assert "peak_rss_bytes" not in early


def test_report_retains_failed_build_and_rejects_changed_conditions(tmp_path):
    spec = {"run_id": "interaction-1", "suite": "interaction", "warm_queries": 100, "probe": False, "workers": 8}
    record = {"run": spec, "status": "timeout", "process_seconds": 120, "peak_process_tree_rss_bytes": 100,
              "result": None, "completed_build": {"build_seconds": 30, "database_bytes": 40,
              "coverage": {"errors": [], "contexts": {"Root.tla": {"coverage": "partial"}}}}}
    path = tmp_path / "interaction-1.json"
    path.write_text(json.dumps(record))
    summary = report._run(tmp_path, "interaction", 1, ["Root.tla"], {"workers": 8}, ["S01"])
    assert not summary["passed"] and summary["build_seconds"] == 30
    assert "query_p95_seconds" not in summary
    with pytest.raises(ValueError, match="Unexpected workload"):
        report._run(tmp_path, "interaction", 1, ["Root.tla"], {"workers": 4}, ["S01"])


def test_incremental_baseline_uses_submitted_job(monkeypatch):
    service = Mock()
    service.config.execution_limits.timeout_seconds = 30
    service.submit_verification.return_value.items = [{"job_id": "new", "result": None}]
    service.get_job_status.return_value.items = [{"job_id": "new", "result": {"outcome": "passed"}}]
    evidence = {"job_id": "new", "freshness": "current"}
    service.get_evidence.return_value.items = [{"job_id": "old"}, evidence]
    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    assert runner._baseline_evidence(service, "Root.tla", "snapshot") == evidence
    service.get_job_status.assert_called_once_with("new")


def test_incremental_baseline_reports_pending_cancellation(monkeypatch):
    service = Mock()
    service.config.execution_limits.timeout_seconds = 1
    service.submit_verification.return_value.items = [{"job_id": "pending", "result": None}]
    service.cancel_job.return_value.items = [{"job_id": "pending", "result": None}]
    ticks = iter([0, 12])
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(ticks))
    with pytest.raises(TimeoutError, match="Cancellation pending for job pending"):
        runner._baseline_evidence(service, "Root.tla", "snapshot")
    service.cancel_job.assert_called_once_with("pending")
    service.get_evidence.assert_not_called()
