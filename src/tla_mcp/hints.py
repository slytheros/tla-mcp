"""Diagnostic hints: turn raw toolchain output into actionable guidance.

Pure functions only -- no I/O -- so every rule is unit-testable with
synthetic stderr text.  The rules encode empirically verified failure
modes of the tla2tools 1.7.4 toolchain (see docs/design-notes.md).
"""

from __future__ import annotations

import re

from tla_mcp.toolchain import Status

#: ``THEOREM name ASSUME ...`` fails; ``THEOREM name == ASSUME ...`` works.
_THEOREM_ASSUME_RE = re.compile(r"\bTHEOREM\s+[A-Za-z_][A-Za-z_0-9]*\s+ASSUME\b")
#: A proof step line like ``<1>Name ...`` missing its ``==``/dot syntax.
#: Well-formed steps (``<1>n. expr`` and ``<1>Name == expr``) must not match:
#: the lookahead rejects a following ``==`` or ``.`` token.
_BAD_STEP_RE = re.compile(r"^\s*<\d+>[^\s.=]+\s+(?!(?:==|\.)\s)", re.MULTILINE)
_QED_RE = re.compile(r"\bQED\b")
_EXTENDS_RE = re.compile(r"\bEXTENDS\b")

THEOREM_SYNTAX_HINT = (
    "TLA+ requires 'THEOREM name == <formula>'; 'THEOREM name ASSUME A PROVE A' "
    "is a parse error. Inside PROOF blocks, steps are '<n> name == <formula>' "
    "followed by 'BY ...', 'QED', or 'OBVIOUS'."
)


def hints_for_status(
    status: Status,
    *,
    stderr: str = "",
    source_text: str | None = None,
    module_names: tuple[str, ...] = (),
    include_dirs: tuple[str, ...] = (),
) -> list[str]:
    """Return zero or more human-readable hints for a run outcome."""
    hints: list[str] = []
    if status is Status.OK:
        return hints
    if status is Status.TIMEOUT:
        hints.append(
            "The analysis run exceeded its timeout. Large specs with many "
            "module instances expand combinatorially; raise TLA_MCP_TIMEOUT, "
            "or analyse a smaller entry module first."
        )
    elif status is Status.OOM:
        hints.append(
            "The JVM ran out of memory. Module instantiation (INSTANCE ... WITH) "
            "expands each copy into full symbol sets; deep specs can need many "
            "gigabytes. Raise the heap via TLA_MCP_JAVA_OPTS (e.g. '-Xmx12g'), "
            "or use tla_check (semantic check only, ~100x cheaper) to validate "
            "the spec before attempting a full analysis."
        )
    elif status is Status.PARSE_ERROR:
        hints.extend(_parse_hints(stderr, source_text))
    elif status is Status.MISSING_MODULE:
        hints.append(
            "A module could not be found. tla-mcp searches the spec's directory "
            "plus any include_dirs you pass; standard modules (Naturals, "
            "Integers, FiniteSets, Sequences, Functions, Reals, TLC, ...) ship "
            "inside the tla2tools jar and need no setup. Add the directory "
            "containing the missing module via include_dirs."
        )
        if module_names:
            hints.append(f"Modules seen so far: {', '.join(module_names[:40])}.")
        if include_dirs:
            hints.append(f"Currently searched: {', '.join(include_dirs)}.")
    elif status is Status.SEMANTIC_ERROR:
        hints.append(
            "SANY reported a semantic problem (unbound or undefined symbol, "
            "EXTENDS/export issue, or circular definition). Check the module "
            "header EXTENDS list and that every referenced symbol is defined "
            "or exported. Proof steps must be defined before they are used in "
            "a later BY clause."
        )
    elif status is Status.INVALID_INPUT:
        hints.append(
            "The tla2tools jar rejected the command line. This usually means a "
            "tla-mcp/toolchain version mismatch; verify the jar is tla2tools "
            "1.7.4 (TLA_MCP_JAR)."
        )
    else:  # TOOL_ERROR and anything unexpected
        hints.append(
            "The analysis tool exited abnormally. Inspect stderr_tail for the "
            "JVM message; common causes are a missing jar, a corrupted export, "
            "or an unsupported command-line option."
        )
    return hints


def _parse_hints(stderr: str, source_text: str | None) -> list[str]:
    hints = [
        (
            "SANY reports the first syntax error above the 'Could not parse module' "
            "line in stderr; tla-mcp shows the tail only, so re-run the check with "
            "the full stderr if needed."
        )
    ]
    if source_text:
        if _THEOREM_ASSUME_RE.search(source_text):
            hints.append(THEOREM_SYNTAX_HINT)
        if _BAD_STEP_RE.search(source_text):
            hints.append(
                "A numbered proof step looks malformed. Expected '<n> Name == "
                "<formula> BY <justification>' (the '==' is mandatory, and a "
                "step's BY clause must name facts defined at the same or a "
                "lower level)."
            )
        if source_text.count("(*") != source_text.count("*)"):
            hints.append(
                "Unbalanced block comments: '(*' and '*)' counts differ. TLA+ "
                "block comments nest, so a stray '*)' can silently terminate a "
                "comment early and expose raw text to the parser."
            )
    return hints