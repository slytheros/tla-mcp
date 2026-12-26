"""Stage a captured workspace, run the selected tool and translate its output."""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from tla_mcp.adapters import tlapm, tlc
from tla_mcp.adapters.artifacts import stage_file, stage_sources
from tla_mcp.adapters.process import ProcessResult
from tla_mcp.domain import WorkspaceConfig
from tla_mcp.proof_context import _assume_clause, proof_selection
from tla_mcp.queries import QueryStore
from tla_mcp.verification_policy import Execution, ProofSelection, Verdict, VerificationRequest, check_request
from tla_mcp.workspace import capture_workspace

RunTool = Callable[[list[str], Path, float], ProcessResult]


class ToolRunner:
    def __init__(self, config: WorkspaceConfig, queries: QueryStore | None):
        self.config = config
        self.queries = queries

    def execute(self, request: VerificationRequest, directory: Path, run_tool: RunTool) -> Execution:
        work = directory / "work"
        try:
            check_request(request, self.config.execution_limits)
            contexts, snapshot = capture_workspace(self.config)
            if snapshot.id != request.snapshot_id:
                raise ValueError("Snapshot changed while queued")
            context = next((c for c in contexts if c.root_module == request.target), None)
            if context is None:
                raise ValueError("Unknown target in the selected snapshot")
            module = Path(request.target).name
            cfg = None
            digest = None
            work.mkdir()
            stage_sources(self.config, context, snapshot, work)
            if request.tool == "tlapm":
                return self._run_proof(directory, request, context.id, snapshot.toolchain_digest, work, run_tool)
            if request.configuration:
                cfg = Path(request.configuration).name
                digest = stage_file(
                    self.config.root / request.configuration,
                    request.configuration,
                    self.config.root,
                    dict(snapshot.source_digests),
                    work / cfg,
                )
            tools = self.config.toolchain
            command = tlc.command(
                tools.java, tools.tla2tools_jar, work, module, cfg, request.memory_mib, request.workers
            )
            run = run_tool(command, work, request.timeout_seconds)
            if run.cancelled:
                verdict = Verdict("cancelled")
            elif run.timed_out:
                verdict = Verdict("timed_out", "Verification exceeded its time budget")
            elif cfg:
                verdict = tlc.tlc_verdict(work, run.returncode)
            else:
                verdict = tlc.sany_verdict(work, module, run.returncode)
            for name in ("stdout", "stderr", "trace.jsonl"):
                if (work / name).exists():
                    (work / name).rename(directory / name)
            return Execution(verdict, identity=snapshot.toolchain_digest, digest=digest, code=run.returncode)
        except ValueError as exc:
            return Execution(Verdict("invalid_input", str(exc)))
        except (OSError, sqlite3.Error, KeyError, RuntimeError) as exc:
            return Execution(Verdict("tool_error", str(exc)))

    def _run_proof(self, directory: Path, request: VerificationRequest, context_id: str,
                   identity: str, work: Path, run_tool: RunTool) -> Execution:
        selection = ProofSelection(request.target)
        if request.proof is not None:
            if self.queries is None:
                raise ValueError("Index the selected snapshot before requesting a named proof")
            source = (work / Path(request.target).name).read_text()
            try:
                selection = proof_selection(
                    self.queries, request.snapshot_id, context_id, request.target, request.proof, source
                )
            except KeyError:
                raise ValueError("Index the selected snapshot before requesting a named proof") from None

        executable = self.config.toolchain.tlapm
        deadline = time.monotonic() + request.timeout_seconds
        probe = work / "probe"
        probe.mkdir()
        help_run = run_tool([str(executable), "--help"], probe, request.timeout_seconds)
        for name in ("stdout", "stderr"):
            if (probe / name).exists():
                (probe / name).rename(directory / f"help-{name}")
        if help_run.cancelled or help_run.timed_out or help_run.returncode:
            outcome = "cancelled" if help_run.cancelled else "timed_out" if help_run.timed_out else "tool_error"
            return Execution(Verdict(outcome, "TLAPM capability probe did not complete"), identity=identity)
        help_text = (directory / "help-stdout").read_text() + "\n" + (directory / "help-stderr").read_text()
        try:
            command = tlapm.command(executable, selection, help_text)
        except RuntimeError as exc:
            return Execution(Verdict("unavailable", str(exc)), identity=identity)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return Execution(Verdict("timed_out", "TLAPM exceeded its time budget"), identity=identity)
        run = run_tool(command, work, remaining)
        for name in ("stdout", "stderr"):
            if (work / name).exists():
                (work / name).rename(directory / name)
        if run.cancelled:
            return Execution(Verdict("cancelled"), identity=identity)
        with (directory / "stderr").open("rb") as stream:
            report = tlapm.parse_report(stream.read(tlapm.MAX_REPORT_BYTES + 1), selection, identity)
        strict = "--strict" in command
        if run.timed_out:
            report.outcome, report.diagnostic = "timed_out", "TLAPM exceeded its time budget"
            report.complete = False
        elif run.returncode not in (0, 10, 11, 12) or (run.returncode and report.outcome == "passed"):
            report.outcome, report.diagnostic = "tool_error", f"Unexpected TLAPM exit {run.returncode}"
            report.complete = False
        elif not strict and report.outcome == "passed":
            report.outcome, report.diagnostic = "unavailable", "TLAPM lacks strict incomplete-proof checks"
        with (directory / "obligations.jsonl").open("x") as stream:
            for obligation in report.obligations:
                record = asdict(obligation)
                record["context_id"] = context_id
                for attempt in record["attempts"]:
                    attempt["hypotheses"] = _assume_clause(attempt["text"]) if attempt["text"] else None
                stream.write(json.dumps(record) + "\n")
        statuses = {attempt.freshness for obligation in report.obligations for attempt in obligation.attempts}
        evidence = {
            "cache": "cached" if "cached" in statuses else "fresh" if statuses == {"fresh"} else "unknown",
            "selection": asdict(selection), "context_id": context_id, "strict": strict, "complete": report.complete,
            "reported_count": report.count, "obligation_count": len(report.obligations),
            "missing": report.missing, "omitted": report.omitted,
        }
        return Execution(Verdict(report.outcome, report.diagnostic), identity=identity,
                         code=run.returncode, evidence=evidence)
