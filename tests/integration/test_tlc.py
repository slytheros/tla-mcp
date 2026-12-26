import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from tla_mcp.adapters.tlc import tlc_verdict
from tla_mcp.domain import ExecutionLimits, ToolchainConfig, WorkspaceConfig
from tla_mcp.main import WorkspaceService
from tla_mcp.toolchain import discover_toolchain

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux subreaper")


@pytest.fixture
def service(tmp_path):
    tc, errors = discover_toolchain()
    if not tc:
        pytest.skip("; ".join(errors))
    shutil.copytree(Path(__file__).parents[1] / "fixtures/verification", tmp_path, dirs_exist_ok=True)
    config = WorkspaceConfig(
        tmp_path,
        toolchain=ToolchainConfig(Path(shutil.which(tc.java)).resolve(), tc.jar),
        execution_limits=ExecutionLimits(enabled=True, max_workers=2, memory_mib=256),
    )
    return WorkspaceService(config)


def finish(service, job):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if result := service.jobs.result(job):
            return result
        time.sleep(0.05)
    pytest.fail("Job did not finish")


def test_concurrent_checks_and_trace(service):
    def submit(cfg):
        return service.submit_verification("tlc", "Counter.tla", cfg).items[0]["job_id"]

    positive = submit("Pass.cfg")
    negative = submit("Fail.cfg")
    good, bad = finish(service, positive), finish(service, negative)
    assert good.outcome == "passed", good
    assert bad.outcome == "property_violated", bad
    assert good.configuration_digest != bad.configuration_digest
    assert bad.evidence == {"exit_code": 12, "trace_states": 3}
    assert "Small" in bad.diagnostics[0]
    for job in (positive, negative):
        directory = service.jobs.root / job
        assert directory.stat().st_mode & 0o777 == 0o700
        assert (directory / "stdout").is_file()
        assert not any(path.is_dir() for path in directory.iterdir())
    trace = (service.jobs.root / negative / "trace.jsonl").read_text().splitlines()
    assert [json.loads(line)["state"] for line in trace] == [1, 2, 3]
    page = service.get_counterexample(negative, limit=2)
    assert page.page_truncated and page.next_cursor
    assert [item["state"] for item in page.items] == [1, 2]
    last = service.get_counterexample(negative, limit=2, cursor=page.next_cursor)
    assert last.items[0]["state"] == 3 and "x = 2" in last.items[0]["text"]
    assert not last.next_cursor
    with pytest.raises(ValueError, match="cursor"):
        service.get_counterexample(positive, limit=2, cursor=page.next_cursor)
    with pytest.raises(ValueError, match="cursor"):
        service.get_counterexample(negative, limit=1, cursor=page.next_cursor)
    assert service.cancel_job(negative).items[0]["state"] == "completed"
    (service.jobs.root / negative / "trace.jsonl").unlink()
    assert service.get_counterexample(negative).items[0]["state"] == 1
    direct = service.jobs.get_evidence(good.snapshot_id, "Counter.tla")
    assert direct.items[0]["freshness"] == "current"
    evidence = service.get_evidence(good.snapshot_id, "Counter.tla")
    item = next(i for i in evidence.items if i["job_id"] == positive)
    assert item["kind"] == "finite-check" and item["freshness"] == "current"
    assert not item["project_approved"]
    blob = service.jobs.root / "artifacts" / item["artifacts"]["stdout"]
    assert blob.read_bytes() == (service.jobs.root / positive / "stdout").read_bytes()
    blob.write_bytes(b"changed")
    damaged = service.get_evidence(good.snapshot_id, "Counter.tla")
    assert damaged.completeness == "partial"
    assert next(i for i in damaged.items if i["job_id"] == positive)["freshness"] == "unknown"
    blob.write_bytes((service.jobs.root / positive / "stdout").read_bytes())
    (service.config.root / "Pass.cfg").write_text("Changed")
    assert service.get_evidence(good.snapshot_id, "Counter.tla").items[0]["freshness"] == "stale"


@pytest.mark.parametrize(
    ("property_name", "definition", "expected"),
    [
        ("INVARIANT", "x > 0", "initial state"),
        ("PROPERTY", "<> (x = 9)", "Stuttering"),
    ],
)
def test_initial_and_temporal_counterexamples(service, property_name, definition, expected):
    root = service.config.root
    module = root / "Counter.tla"
    module.write_text(module.read_text().replace("====", f"Check == {definition}\n===="))
    (root / "Check.cfg").write_text(f"INIT Init\nNEXT Next\n{property_name} Check\n")
    job = service.submit_verification("tlc", "Counter.tla", "Check.cfg").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "property_violated", result
    assert expected in service.get_counterexample(job).items[-1]["text"]


def test_invalid_configuration(service):
    job = service.submit_verification("tlc", "Counter.tla", "Invalid.cfg").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "invalid_input", result


def test_sany_and_snapshot_selection(service):
    job = service.submit_verification("sany", "Counter.tla").items[0]["job_id"]
    result = finish(service, job)
    assert result.outcome == "passed", result
    (service.config.root / "Counter.tla").write_text("---- MODULE Counter ----\nX == (\n====\n")
    assert service.get_job_status(job).stale
    with pytest.raises(ValueError, match="snapshot"):
        service.submit_verification("sany", "Counter.tla", snapshot_id=result.snapshot_id)
    invalid = service.submit_verification("sany", "Counter.tla").items[0]["job_id"]
    assert finish(service, invalid).outcome == "invalid_input"


@pytest.mark.parametrize(
    "output",
    ["", "Model checking completed. No error has been found.", "@!@!@STARTMSG 2193:0 @!@!@\nModel checking completed."],
)
def test_missing_or_incomplete_protocol(tmp_path, output):
    (tmp_path / "stdout").write_text(output)
    assert tlc_verdict(tmp_path, 0).outcome == "incomplete"
