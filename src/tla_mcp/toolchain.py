"""Java toolchain discovery, command construction, and output classification.

Empirically verified facts baked in here (see docs/design-notes.md):

* ``java -jar <jar>`` invokes TLC. Use ``java -cp <jar> <mainclass>``
  to dispatch SANY and its XML exporter.
* ``tla2sany.xml.XMLExporter`` writes the export to **stdout**; the run
  layer redirects it to a file.
* ``tla2sany.SANY`` has no ``-I`` flag; module search paths are supplied
  via ``-DTLA-Library=<pathsep-joined dirs>`` (read through
  ``SimpleFilenameToStream.TLA_LIBRARY``).  SANY emits no XML -- it is
  used only as a fast semantic/type check.
* Exit code alone is not a success signal: classification scans stderr
  markers in addition to the return code.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import zipfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

TOOLCHAIN_ID = "tla2tools-1.7.4"
DEFAULT_JAR_NAME = "tla2tools-1.7.4.jar"
ANALYSIS_MAIN = "tla2sany.xml.XMLExporter"
CHECK_MAIN = "tla2sany.SANY"
TLA_LIBRARY_PROPERTY = "TLA-Library"
STANDARD_MODULES_DIR = "tla2sany/StandardModules"

ENV_JAVA = "TLA_MCP_JAVA"
ENV_JAR = "TLA_MCP_JAR"
ENV_JAVA_OPTS = "TLA_MCP_JAVA_OPTS"
ENV_TIMEOUT = "TLA_MCP_TIMEOUT"
ENV_STATE_DIR = "TLA_MCP_STATE_DIR"

DEFAULT_TIMEOUT_S = 900.0
#: stderr markers, ordered most-specific first.
_OOM_MARKERS = ("OutOfMemoryError", "GC overhead limit exceeded", "Java heap space")
_PARSE_MARKERS = ("Could not parse module", "Parse error", "Illegal character", "syntax error")
_SEMANTIC_MARKERS = (
    "Unbound symbol",
    "Semantic Error",
    "Multiply-defined symbol",
    "is not defined",
    "has no definition",
    "Undefined",
    "does not export",
    "circular",
)
_MISSING_MODULE_MARKERS = ("Could not find module", "not found in", "FileNotFound", "does not exist")
_INVALID_INPUT_MARKERS = ("unrecognized option", "Invalid usage", "usage:")


class Status(StrEnum):
    OK = "ok"
    PARSE_ERROR = "parse_error"
    SEMANTIC_ERROR = "semantic_error"
    MISSING_MODULE = "missing_module"
    OOM = "oom"
    TIMEOUT = "timeout"
    INVALID_INPUT = "invalid_input"
    TOOL_ERROR = "tool_error"


@dataclass(frozen=True, slots=True)
class Toolchain:
    java: str
    jar: Path
    java_opts: tuple[str, ...] = ()
    timeout_s: float = DEFAULT_TIMEOUT_S

    @property
    def toolchain_id(self) -> str:
        return TOOLCHAIN_ID


def state_dir() -> Path:
    """Root directory for toolchain, runtime staging and cache data."""
    env = os.environ.get(ENV_STATE_DIR)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "tla-mcp"


def discover_toolchain() -> tuple[Toolchain | None, list[str]]:
    """Locate ``java`` and the tla2tools jar.

    Returns ``(toolchain, errors)``; ``toolchain`` is ``None`` when the
    environment is not usable, with one human-readable entry per problem.
    """
    errors: list[str] = []
    java = os.environ.get(ENV_JAVA) or shutil.which("java")
    if not java:
        errors.append(
            "java executable not found. Install a JRE/JDK 11+ or set "
            f"{ENV_JAVA}=/path/to/java."
        )
    jar_env = os.environ.get(ENV_JAR)
    jar = (Path(jar_env).expanduser() if jar_env else state_dir() / "toolchain" / DEFAULT_JAR_NAME).resolve()
    if not jar.is_file():
        errors.append(
            "tla2tools jar not found at "
            f"{jar}. Download tla2tools 1.7.4 from "
            "https://github.com/tlaplus/tlaplus/releases (asset tla2tools.jar) "
            f"and place it there, or set {ENV_JAR}=/path/to/tla2tools.jar."
        )
    raw_opts = os.environ.get(ENV_JAVA_OPTS, "")
    java_opts = tuple(raw_opts.split()) if raw_opts else ("-Xmx8g",)
    raw_timeout = os.environ.get(ENV_TIMEOUT)
    timeout_s = DEFAULT_TIMEOUT_S
    if raw_timeout is not None:
        try:
            timeout_s = float(raw_timeout)
            if timeout_s <= 0:
                raise ValueError
        except ValueError:
            errors.append(f"{ENV_TIMEOUT} must be a positive number of seconds; got {raw_timeout!r}.")
            timeout_s = DEFAULT_TIMEOUT_S
    if errors:
        return None, errors
    return Toolchain(java=java, jar=jar, java_opts=java_opts, timeout_s=timeout_s), []


def ensure_runtime_dirs() -> Path:
    """Create the state directory layout; returns the state dir."""
    root = state_dir()
    for sub in ("toolchain", "run", "stdlib", "cache"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


def packaged_data_dir() -> Path:
    """Directory holding package data (currently just ``TLAPS.tla``)."""
    from importlib import resources

    pkg = resources.files("tla_mcp")
    assert pkg is not None
    return Path(str(pkg.joinpath("data")))  # type: ignore[arg-type]


def stage_stdlib() -> tuple[Path, list[str]]:
    """Copy bundled ``TLAPS.tla`` into the state dir; returns (dir, warnings).

    A user-modified file already present is never overwritten.
    """
    warnings: list[str] = []
    stdlib = state_dir() / "stdlib"
    stdlib.mkdir(parents=True, exist_ok=True)
    target = stdlib / "TLAPS.tla"
    packaged = packaged_data_dir() / "TLAPS.tla"
    if not packaged.is_file():
        warnings.append(f"packaged TLAPS.tla missing at {packaged}; SMT proofs will not resolve.")
        return stdlib, warnings
    if not target.exists():
        shutil.copyfile(packaged, target)
    elif target.read_bytes() != packaged.read_bytes():
        warnings.append(f"using existing {target}; it differs from the bundled copy and was kept.")
    return stdlib, warnings


def standard_module_names(jar: Path) -> frozenset[str]:
    """Names of the standard modules shipped inside the tla2tools jar."""
    names: set[str] = set()
    try:
        with zipfile.ZipFile(jar) as zf:
            for name in zf.namelist():
                if name.startswith(STANDARD_MODULES_DIR + "/") and name.endswith(".tla"):
                    names.add(Path(name).name[: -len(".tla")])
    except (OSError, zipfile.BadZipFile):
        pass
    return frozenset(names)


def standard_module_source(jar: Path, module: str) -> str | None:
    """Source text of a standard module from inside the jar, if present."""
    entry = f"{STANDARD_MODULES_DIR}/{module}.tla"
    try:
        with zipfile.ZipFile(jar) as zf:
            if entry in zf.namelist():
                return zf.read(entry).decode("utf-8", errors="replace")
    except (OSError, zipfile.BadZipFile):
        pass
    return None


def analysis_command(tc: Toolchain, spec: Path, include_dirs: tuple[Path, ...]) -> list[str]:
    """``java -cp <jar> XMLExporter -o [-I dir]... FILE`` (XML to stdout)."""
    cmd: list[str] = [tc.java, *tc.java_opts, "-cp", str(tc.jar), ANALYSIS_MAIN, "-o"]
    for d in include_dirs:
        cmd += ["-I", str(d)]
    cmd.append(str(spec))
    return cmd


def check_command(tc: Toolchain, spec: Path, include_dirs: tuple[Path, ...]) -> list[str]:
    """``java -D SANY semantic check command (no XML output)."""
    lib = os.pathsep.join(str(d) for d in include_dirs)
    cmd: list[str] = [tc.java, *tc.java_opts]
    if lib:
        cmd.append(f"-D{TLA_LIBRARY_PROPERTY}={lib}")
    cmd += ["-cp", str(tc.jar), CHECK_MAIN, str(spec)]
    return cmd


@dataclass(frozen=True, slots=True)
class RunOutcome:
    status: Status
    returncode: int | None
    duration_s: float
    stdout_tail: str = ""
    stderr_tail: str = ""
    error_markers: tuple[str, ...] = ()
    output_bytes: int = 0
    command: tuple[str, ...] = ()


def _scan_markers(text: str) -> tuple[str, ...]:
    found: list[str] = []
    low = text.lower()
    for group in (_OOM_MARKERS, _INVALID_INPUT_MARKERS, _MISSING_MODULE_MARKERS, _PARSE_MARKERS, _SEMANTIC_MARKERS):
        for marker in group:
            if marker.lower() in low:
                found.append(marker)
    return tuple(found)


def classify(
    *,
    returncode: int | None,
    stdout: str = "",
    stderr: str = "",
    output_bytes: int = 0,
    timeout_hit: bool = False,
    expect_output: bool = True,
) -> Status:
    """Map a finished subprocess run onto a :class:`Status`.

    Order matters: OOM and timeout are checked before marker scans because
    a killed JVM may print fragments of several categories.

    ``expect_output`` is False for tools that are silent on success (the SANY
    semantic check): return code 0 without error markers is then a valid OK.
    """
    if timeout_hit:
        return Status.TIMEOUT
    low = f"{stderr}\n{stdout}".lower()
    if any(m.lower() in low for m in _OOM_MARKERS):
        return Status.OOM
    if any(m.lower() in low for m in _INVALID_INPUT_MARKERS):
        return Status.INVALID_INPUT
    if any(m.lower() in low for m in _MISSING_MODULE_MARKERS):
        return Status.MISSING_MODULE
    if any(m.lower() in low for m in _PARSE_MARKERS):
        return Status.PARSE_ERROR
    if any(m.lower() in low for m in _SEMANTIC_MARKERS):
        return Status.SEMANTIC_ERROR
    if returncode == 0 and (output_bytes > 0 or not expect_output):
        return Status.OK
    return Status.TOOL_ERROR


def _tail(text: str, limit: int = 4000) -> str:
    return text[-limit:] if len(text) > limit else text


def run_process(
    tc: Toolchain,
    cmd: list[str],
    *,
    stdout_path: Path | None = None,
    cwd: Path | None = None,
    expect_output: bool | None = None,
    env: dict[str, str] | None = None,
) -> RunOutcome:
    """Run a toolchain command, classifying the outcome.

    ``stdout_path`` redirects stdout (XMLExporter writes its export there);
    stderr is always captured and tails are kept on the outcome.

    ``expect_output`` defaults to True when stdout is redirected to a file
    (XMLExporter always writes XML) and False in capture mode, where a silent
    success (the SANY check) must still classify as :attr:`Status.OK`.
    """
    if expect_output is None:
        expect_output = stdout_path is not None
    start = time.monotonic()
    timeout_hit = False
    stdout_text = ""
    stderr_text = ""
    output_bytes = 0
    returncode: int | None = None
    try:
        if stdout_path is not None:
            with stdout_path.open("wb") as out_fh:
                proc = subprocess.run(
                    cmd,
                    stdout=out_fh,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    timeout=tc.timeout_s,
                    check=False,
                )
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                cwd=cwd,
                env=env,
                timeout=tc.timeout_s,
                check=False,
            )
        if stdout_path is None and proc.stdout is not None:
            stdout_text = proc.stdout.decode("utf-8", errors="replace")
            output_bytes = len(proc.stdout)
        stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace")
        returncode = proc.returncode
        if stdout_path is not None and stdout_path.is_file():
            output_bytes = stdout_path.stat().st_size
    except subprocess.TimeoutExpired as exc:
        timeout_hit = True
        raw = exc.stderr if isinstance(exc.stderr, bytes) else (exc.stderr or "").encode()
        stderr_text = raw.decode("utf-8", errors="replace")
        if stdout_path is not None and stdout_path.is_file():
            output_bytes = stdout_path.stat().st_size
    except OSError as exc:
        stderr_text = f"failed to launch: {exc}"
        returncode = None
    status = classify(
        returncode=returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        output_bytes=output_bytes,
        timeout_hit=timeout_hit,
        expect_output=expect_output,
    )
    return RunOutcome(
        status=status,
        returncode=returncode,
        duration_s=round(time.monotonic() - start, 3),
        stdout_tail=_tail(stdout_text),
        stderr_tail=_tail(stderr_text),
        error_markers=_scan_markers(stderr_text),
        output_bytes=output_bytes,
        command=tuple(cmd),
    )


def run_analysis(tc: Toolchain, spec: Path, include_dirs: tuple[Path, ...], xml_out: Path) -> RunOutcome:
    """Run XMLExporter for ``spec``, writing the export to ``xml_out``."""
    return run_process(tc, analysis_command(tc, spec.resolve(), tuple(p.resolve() for p in include_dirs)), stdout_path=xml_out, cwd=ensure_runtime_dirs() / "run")


def run_check(tc: Toolchain, spec: Path, include_dirs: tuple[Path, ...]) -> RunOutcome:
    """Run the SANY semantic checker for ``spec`` (no XML output)."""
    return run_process(tc, check_command(tc, spec.resolve(), tuple(p.resolve() for p in include_dirs)), cwd=ensure_runtime_dirs() / "run")
