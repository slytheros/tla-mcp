"""TLAPM Toolbox v1. The caller supplies a single staged module and an approved executable."""

import re
from dataclasses import dataclass, field
from pathlib import Path

from tla_mcp.domain import SourceSpan

MAX_REPORT_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class ProofSelection:
    module: str
    start_line: int = 0
    end_line: int = 0
    symbol_id: str | None = None
    kind: str = "module"

    def __post_init__(self):
        if (self.start_line, self.end_line) != (0, 0) and not 1 <= self.start_line <= self.end_line:
            raise ValueError("Invalid proof line range")

    def contains(self, span: SourceSpan) -> bool:
        return not self.start_line or self.start_line <= span.start_line <= span.end_line <= self.end_line


@dataclass(frozen=True)
class Attempt:
    status: str
    prover: str
    method: str | None
    reason: str | None
    freshness: str
    fingerprint: str | None
    text: str | None


@dataclass
class Obligation:
    id: int
    span: SourceSpan
    text: str
    fingerprint: str | None
    attempts: list[Attempt] = field(default_factory=list)
    status: str = "pending"


@dataclass
class ProofReport:
    selection: ProofSelection
    tool_identity: str
    outcome: str = "tool_error"
    diagnostic: str = ""
    count: int | None = None
    missing: int = 0
    omitted: int = 0
    obligations: list[Obligation] = field(default_factory=list)
    complete: bool = False


def command(executable: Path, selection: ProofSelection, help_text: str) -> list[str]:
    flags = set(re.findall(r"(?m)^\s*(--[\w-]+)\b", help_text))
    if not {"--toolbox", "--printallobs", "--threads", "--nofp"} <= flags:
        raise RuntimeError("Unsupported TLAPM Toolbox capabilities")
    args = [str(executable), "--threads", "1", "--nofp", "--printallobs"]
    for flag in ("--strict", "--fpp"):
        if flag in flags:
            args.append(flag)
    return [*args, "--toolbox", str(selection.start_line), str(selection.end_line), Path(selection.module).name]


def _messages(stream: bytes):
    """Keep free-form log text separate from framed payloads, including multiline sequents."""
    fields = None
    key = ""
    for line in stream.decode("utf-8").split("\n"):
        line = line.removesuffix("\r")
        if line == "@!!BEGIN" and fields is None:
            fields = {}
        elif line == "@!!END" and fields is not None:
            yield fields
            fields = None
        elif line.startswith("@!!"):
            key, separator, value = line[3:].partition(":")
            if fields is None or not separator or not key or key in fields:
                raise ValueError("Malformed Toolbox frame")
            fields[key] = value
        elif fields is None:
            yield line
        elif key in ("obl", "msg", "reason"):
            fields[key] += "\n" + line
        else:
            raise ValueError("Unexpected Toolbox payload")
    if fields is not None:
        raise ValueError("Truncated Toolbox frame")


def _number(value: str) -> int:
    if not re.fullmatch(r"0|[1-9][0-9]{0,9}", value):
        raise ValueError("Invalid Toolbox number")
    return int(value)


def _obligation(report: ProofReport, by_id: dict[int, Obligation], fields: dict[str, str]) -> None:
    if fields.keys() - {"type", "id", "loc", "status", "obl", "fp", "prover", "meth", "reason", "already"}:
        raise ValueError("Unknown obligation field")
    if any(len(fields.get(key, "")) > 256 for key in ("fp", "prover")):
        raise ValueError("Oversized prover or fingerprint")
    identity = _number(fields["id"])
    loc = tuple(map(_number, fields["loc"].split(":")))
    if not identity or len(loc) != 4 or not all(loc) or loc[:2] > loc[2:]:
        raise ValueError("Invalid obligation identity or location")
    span = SourceSpan(report.selection.module, *loc)
    if not report.selection.contains(span):
        raise ValueError("Obligation outside the selected proof")
    status = fields["status"]
    text = fields.get("obl", "").strip()
    fingerprint = fields.get("fp")
    if status == "to be proved":
        if report.count is not None or identity in by_id or not text:
            raise ValueError("Invalid initial obligation")
        item = Obligation(identity, span, text, fingerprint)
        by_id[identity] = item
        report.obligations.append(item)
        return
    item = by_id.get(identity)
    if report.count is None or not item or item.span != span or item.status in ("proved", "trivial", "interrupted"):
        raise ValueError("Unexpected obligation update")
    if fingerprint:
        if item.fingerprint and item.fingerprint != fingerprint:
            raise ValueError("Conflicting obligation fingerprint")
        item.fingerprint = fingerprint
    if status in ("normalized", "being proved"):
        item.status = "pending"
        return
    prover = fields.get("prover", "")
    if status not in ("proved", "trivial", "failed", "interrupted") or not prover:
        raise ValueError("Unknown obligation status or prover")
    if status in ("proved", "trivial") and not text:
        raise ValueError("Missing terminal obligation text")
    if status == "trivial" and prover != "tlapm":
        raise ValueError("Unexpected trivial proof provider")
    freshness = {None: "unknown", "true": "cached", "false": "fresh"}.get(fields.get("already"))
    if not freshness:
        raise ValueError("Invalid cached status")
    item.attempts.append(Attempt(status, prover, fields.get("meth"), fields.get("reason"),
                                 freshness, fingerprint, text or None))
    item.status = status


def _classify(report: ProofReport, logs: list[str]) -> None:
    summaries = []
    errors = []
    missing = omitted = 0
    incomplete = False
    empty = False
    for line in logs:
        if match := re.fullmatch(r"\[INFO\]: All (\d+) obligations? proved\.", line):
            summaries.append((0, _number(match[1])))
        elif match := re.fullmatch(r"\[ERROR\]: (\d+)/(\d+) obligations? failed\.", line):
            if not _number(match[1]):
                raise ValueError("Invalid failure summary")
            summaries.append((_number(match[1]), _number(match[2])))
        elif match := re.fullmatch(r'\[ERROR\]: Proof incomplete in module "([^"]+)": '
                                   r'(\d+) missing, (\d+) omitted proof step\(s\)\.', line):
            if match[1] != Path(report.selection.module).stem or incomplete:
                raise ValueError("Unexpected incomplete proof summary")
            incomplete = True
            report.missing, report.omitted = _number(match[2]), _number(match[3])
            if not (report.missing or report.omitted):
                raise ValueError("Invalid incomplete proof counts")
        elif line == "[ERROR]: No proof obligation found for the selected target.":
            empty = True
        elif line.startswith("[ERROR]:") and line != "[ERROR]: Could not prove or check:":
            errors.append(line)
        elif line.startswith("Missing proof at "):
            missing += 1
        elif line.startswith("Omitted proof at "):
            omitted += 1
    if errors:
        raise ValueError(errors[0])
    if missing > report.missing or omitted > report.omitted:
        raise ValueError("Incomplete proof locations disagree with the summary")
    if report.count is None or report.count != len(report.obligations) or (empty and report.count):
        raise ValueError("Missing or inconsistent obligation count")
    if any(item.status == "interrupted" for item in report.obligations):
        report.outcome, report.diagnostic = "incomplete", "Interrupted obligation"
        return
    if any(item.status == "pending" for item in report.obligations):
        raise ValueError("Missing terminal obligation result")
    failed = [item for item in report.obligations if item.status == "failed"]
    if not failed and ("[ERROR]: Could not prove or check:" in logs
                       or any(line.startswith("There were backend errors") for line in logs)):
        raise ValueError("Unaccounted backend failure")
    if summaries != [(len(failed), report.count)]:
        raise ValueError("Missing or inconsistent TLAPM completion summary")
    report.complete = True
    if report.missing or report.omitted:
        report.outcome = "incomplete"
        report.diagnostic = f"{report.missing} missing, {report.omitted} omitted proof steps"
    elif not report.count:
        report.outcome, report.diagnostic = "incomplete", "Empty proof selection"
    elif failed:
        reasons = [item.attempts[-1].reason for item in failed]
        if any(reason not in (None, "false", "timeout", "internal timeout") for reason in reasons):
            unavailable = ("not found", "not available", "unsupported", "cannot handle temporal")
            report.outcome = "unavailable" if any(
                marker in (reason or "").lower() for reason in reasons for marker in unavailable
            ) else "tool_error"
            report.diagnostic = "; ".join(reason for reason in reasons if reason)
        else:
            report.outcome = "proof_failed"
            report.diagnostic = f"{len(failed)}/{report.count} obligations failed"
    else:
        report.outcome = "passed"


def parse_report(stream: bytes, selection: ProofSelection, tool_identity: str) -> ProofReport:
    """Require the initial inventory, all terminal results and the final matching summary.

    IDs need not be contiguous because TLAPM numbers obligations before filtering by line.
    """
    report = ProofReport(selection, tool_identity)
    by_id = {}
    logs = []
    try:
        if len(stream) > MAX_REPORT_BYTES:
            raise ValueError("TLAPM report exceeds the parsing limit")
        for message in _messages(stream):
            if isinstance(message, str):
                logs.append(message)
            elif message.get("type") == "obligation":
                _obligation(report, by_id, message)
            elif message.get("type") == "obligationsnumber" and message.keys() == {"type", "count"}:
                if report.count is not None:
                    raise ValueError("Duplicate obligation count")
                report.count = _number(message["count"])
            elif message.get("type") == "warning" and message.keys() == {"type", "msg"}:
                continue
            elif message.get("type") == "error":
                raise ValueError(message.get("msg") or "Toolbox error")
            else:
                raise ValueError("Unknown Toolbox message")
        _classify(report, logs)
    except (ValueError, KeyError) as exc:
        report.diagnostic = f"Invalid TLAPM report: {exc}"
    return report
