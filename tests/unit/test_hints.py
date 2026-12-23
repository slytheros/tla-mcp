"""Unit tests for the pure hint rules in :mod:`tla_mcp.hints`."""

from __future__ import annotations

import pytest

from tla_mcp.hints import THEOREM_SYNTAX_HINT, hints_for_status
from tla_mcp.toolchain import Status

FAILURE_STATUSES = [
    Status.PARSE_ERROR,
    Status.SEMANTIC_ERROR,
    Status.MISSING_MODULE,
    Status.OOM,
    Status.TIMEOUT,
    Status.INVALID_INPUT,
    Status.TOOL_ERROR,
]


class TestHintsForStatus:
    @pytest.mark.parametrize("status", FAILURE_STATUSES)
    def test_every_failure_status_gets_at_least_one_hint(self, status):
        assert hints_for_status(status)

    def test_ok_gets_none(self):
        assert hints_for_status(Status.OK) == []

    def test_timeout_hint_mentions_env_var(self):
        hints = hints_for_status(Status.TIMEOUT)
        assert len(hints) == 1
        assert "TLA_MCP_TIMEOUT" in hints[0]

    def test_oom_hint_mentions_heap_and_check_tool(self):
        hints = hints_for_status(Status.OOM)
        assert len(hints) == 1
        assert "TLA_MCP_JAVA_OPTS" in hints[0]
        assert "tla_check" in hints[0]

    def test_missing_module_lists_context(self):
        hints = hints_for_status(
            Status.MISSING_MODULE,
            module_names=("A", "B"),
            include_dirs=("/x",),
        )
        assert len(hints) == 3
        assert "Modules seen so far: A, B." in hints
        assert "Currently searched: /x." in hints

    def test_missing_module_without_context(self):
        assert len(hints_for_status(Status.MISSING_MODULE)) == 1

    def test_module_names_capped_at_40(self):
        names = tuple(f"M{i}" for i in range(50))
        hints = hints_for_status(Status.MISSING_MODULE, module_names=names)
        listed = next(h for h in hints if h.startswith("Modules seen so far"))
        assert "M39" in listed
        assert "M40" not in listed


class TestParseHints:
    def test_generic_hint_always_first(self):
        hints = hints_for_status(Status.PARSE_ERROR)
        assert len(hints) == 1
        assert "Could not parse module" in hints[0]

    def test_theorem_assume_syntax_flagged(self):
        src = "THEOREM Thm ASSUME A PROVE A"
        hints = hints_for_status(Status.PARSE_ERROR, source_text=src)
        assert THEOREM_SYNTAX_HINT in hints

    def test_theorem_eq_assume_not_flagged(self):
        src = "THEOREM Thm == ASSUME A PROVE A"
        hints = hints_for_status(Status.PARSE_ERROR, source_text=src)
        assert THEOREM_SYNTAX_HINT not in hints

    @pytest.mark.parametrize("bad", ["<1>1 Base BY DEF Base\n", "<1>Foo Bar\n", "  <12>x y\n"])
    def test_malformed_step_lines_flagged(self, bad):
        hints = hints_for_status(Status.PARSE_ERROR, source_text=bad)
        assert any("malformed" in h for h in hints)

    @pytest.mark.parametrize(
        "good",
        [
            "<1>1. Base BY DEF Base\n",
            "<1>1 == Base BY DEF Base\n",
            "<1>4. QED\n",
            "<1>Name == Base\n",
            "BY ONLY <1>1,<1>2\n",  # step references mid-line are not step lines
        ],
    )
    def test_well_formed_steps_not_flagged(self, good):
        hints = hints_for_status(Status.PARSE_ERROR, source_text=good)
        assert not any("malformed" in h for h in hints)

    def test_unbalanced_comments_flagged(self):
        hints = hints_for_status(Status.PARSE_ERROR, source_text="(* open\nX == 1\n")
        assert any("Unbalanced block comments" in h for h in hints)

    def test_balanced_comments_not_flagged(self):
        hints = hints_for_status(Status.PARSE_ERROR, source_text="(* ok (* nested *) *)\nX == 1\n")
        assert not any("Unbalanced" in h for h in hints)

    def test_no_source_text_gives_only_generic_hint(self):
        hints = hints_for_status(Status.PARSE_ERROR, source_text=None)
        assert len(hints) == 1