"""TLC 1.7.4 tool mode and SANY verification using the approved Java runtime."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from tla_mcp.toolchain import CHECK_MAIN, Status, classify


@dataclass(frozen=True)
class Verdict:
    outcome: str
    diagnostic: str = ""
    trace_states: int = 0


def command(java: Path, jar: Path, work: Path, module: str, cfg: str | None, heap: int, workers: int) -> list[str]:
    args = [
        str(java),
        f"-Xmx{heap}m",
        f"-XX:ActiveProcessorCount={workers}",
        "-XX:-UsePerfData",
        "-Dfile.encoding=UTF-8",
        f"-Djava.io.tmpdir={work}",
        f"-Duser.home={work}",
        "-cp",
        str(jar),
    ]
    if cfg is None:
        return [*args, CHECK_MAIN, module]
    return [*args, "tlc2.TLC", "-tool", "-cleanup", "-workers", str(workers), "-config", cfg, module]


def sany_verdict(work: Path, module: str, code: int) -> Verdict:
    stdout = (work / "stdout").read_text(errors="replace")
    stderr = (work / "stderr").read_text(errors="replace")
    status = classify(returncode=code, stdout=stdout, stderr=stderr, expect_output=False)
    if status in {Status.PARSE_ERROR, Status.SEMANTIC_ERROR, Status.MISSING_MODULE, Status.INVALID_INPUT}:
        return Verdict("invalid_input", status)
    if status != Status.OK:
        return Verdict("tool_error", status)
    if re.search(r"^Semantic processing of module " + re.escape(Path(module).stem) + r"$", stdout, re.MULTILINE):
        return Verdict("passed")
    return Verdict("incomplete", "Missing SANY semantic completion")


_START = re.compile(r"@!@!@STARTMSG (\d+):(\d+) @!@!@")
_END = re.compile(r"@!@!@ENDMSG (\d+) @!@!@")


def _messages(path: Path):
    """Read complete frames. TLC also emits unframed SANY progress lines."""
    current = None
    body = []
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            marker = line.rstrip("\r\n")
            if start := _START.fullmatch(marker):
                if current is not None:
                    raise ValueError("Nested TLC message")
                current = tuple(map(int, start.groups()))
                body = []
            elif end := _END.fullmatch(marker):
                if current is None or int(end[1]) != current[0]:
                    raise ValueError("Mismatched TLC message")
                yield *current, "".join(body).rstrip("\r\n")
                current = None
            elif current is not None:
                body.append(line)
    if current is not None:
        raise ValueError("Truncated TLC message")


def tlc_verdict(work: Path, code: int) -> Verdict:
    """Require positive completion evidence and keep every state of a complete trace."""
    if code in (150, 151):
        return Verdict("invalid_input", "TLC rejected the specification or configuration")
    if code not in (0, 10, 11, 12, 13, 14):
        return Verdict("tool_error", f"TLC exited with {code}")
    started = False
    finished = False
    errors = set()
    violation = ""
    states = 0
    complete = False
    drained = False
    try:
        with (work / "trace.jsonl").open("x") as trace:
            for number, severity, body in _messages(work / "stdout"):
                if finished:
                    raise ValueError("Unexpected message after TLC completion")
                if severity in (1, 2):
                    errors.add(number)
                if number == 2185:
                    started = True
                elif number == 2186:
                    finished = body.startswith("Finished in ")
                elif number == 2193:
                    complete = body.startswith("Model checking completed. No error has been found.")
                elif number == 2199:
                    drained = bool(
                        re.fullmatch(
                            r"[\d,]+ states generated, [\d,]+ distinct states found, "
                            r"0 states left on queue\.",
                            body,
                        )
                    )
                elif number in (2107, 2108, 2110, 2112, 2114, 2116) and severity == 1:
                    violation = body.partition("\n")[0][:1000]
                    if number in (2107, 2108):
                        states = 1
                        trace.write(json.dumps({"state": 1, "text": body}) + "\n")
                elif number in (2216, 2217, 2218) and severity == 4:
                    states += 1
                    if not re.match(rf"^{states}: ", body):
                        raise ValueError("Discontinuous TLC trace")
                    trace.write(json.dumps({"state": states, "text": body}) + "\n")
    except ValueError as exc:
        return Verdict("incomplete", str(exc))
    if 3002 in errors:
        return Verdict("invalid_input", "TLC rejected the specification")
    if not started or not finished:
        return Verdict("incomplete", "Missing TLC start or finish message")
    if code == 0 and complete and drained and not errors and not states:
        return Verdict("passed")
    if code == 12 and errors in ({2107}, {2108}, {2110, 2121}, {2112, 2121}) and states:
        return Verdict("property_violated", violation, states)
    if code == 11 and errors == {2114, 2121} and states:
        return Verdict("property_violated", violation, states)
    if code == 13 and errors == {2116, 2264} and states:
        return Verdict("property_violated", violation, states)
    if code in (10, 14) and errors:
        return Verdict("property_violated", "TLC reported an assumption or assertion violation", states)
    return Verdict("incomplete", "TLC output and exit status do not establish a result")
