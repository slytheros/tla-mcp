"""Unit tests for toolchain discovery, command construction, and classification."""

from __future__ import annotations

import os
import sys
import zipfile
from pathlib import Path

import pytest

from tla_mcp import toolchain
from tla_mcp.toolchain import Status, Toolchain, classify

JUNK_ZIP = b"this is not a zip file"


def _tc(timeout_s: float = 30.0) -> Toolchain:
    return Toolchain(java=sys.executable, jar=Path("/dev/null"), timeout_s=timeout_s)


class TestClassifyPrecedence:
    """OOM > invalid > missing > parse > semantic; timeout beats everything."""

    def test_timeout_beats_everything(self):
        assert classify(returncode=1, stderr="java.lang.OutOfMemoryError", timeout_hit=True) is Status.TIMEOUT

    def test_oom_beats_parse(self):
        assert classify(returncode=1, stderr="OutOfMemoryError\nCould not parse module X") is Status.OOM

    def test_invalid_beats_missing(self):
        assert (
            classify(returncode=2, stderr="unrecognized option: -x\nCould not find module M")
            is Status.INVALID_INPUT
        )

    def test_missing_beats_parse(self):
        assert (
            classify(returncode=1, stderr="Could not find module Foo\nCould not parse module Bar")
            is Status.MISSING_MODULE
        )

    def test_parse_beats_semantic(self):
        assert classify(returncode=1, stderr="Parse error\nUnbound symbol x") is Status.PARSE_ERROR

    def test_semantic_alone(self):
        assert classify(returncode=1, stderr="Semantic Error: Unbound symbol x") is Status.SEMANTIC_ERROR

    def test_markers_are_case_insensitive(self):
        assert classify(returncode=1, stderr="java.lang.outofmemoryerror: heap") is Status.OOM

    def test_stdout_markers_count_too(self):
        assert classify(returncode=1, stdout="Unbound symbol x") is Status.SEMANTIC_ERROR

    def test_ok_needs_rc0_and_output(self):
        assert classify(returncode=0, output_bytes=10) is Status.OK
        assert classify(returncode=0, output_bytes=0) is Status.TOOL_ERROR
        assert classify(returncode=1) is Status.TOOL_ERROR

    def test_silent_success_is_ok_without_expected_output(self):
        # SANY check mode: silence on success is normal.
        assert classify(returncode=0, output_bytes=0, expect_output=False) is Status.OK

    def test_markers_win_over_rc0(self):
        # A JVM can print OOM fragments and still exit 0 on some paths.
        assert classify(returncode=0, output_bytes=5, stderr="Java heap space") is Status.OOM


class TestScanMarkersAndTail:
    def test_scan_markers_group_order(self):
        text = "Semantic Error\nCould not parse module\njava.lang.OutOfMemoryError"
        assert toolchain._scan_markers(text) == ("OutOfMemoryError", "Could not parse module", "Semantic Error")

    def test_scan_markers_case_insensitive(self):
        assert toolchain._scan_markers("unbound symbol") == ("Unbound symbol",)

    def test_scan_markers_empty(self):
        assert toolchain._scan_markers("all good") == ()

    def test_tail_short_unchanged(self):
        assert toolchain._tail("abc") == "abc"

    def test_tail_truncates_to_last_4000(self):
        text = "x" * 10_000
        assert toolchain._tail(text) == "x" * 4000
        assert toolchain._tail(text, limit=10) == "x" * 10


class TestStateDir:
    def test_env_override(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        assert toolchain.state_dir() == tmp_path / "state"

    def test_env_override_expands_user(self, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", "~/tla-mcp-state-test")
        assert toolchain.state_dir() == Path.home() / "tla-mcp-state-test"

    def test_default(self, monkeypatch):
        monkeypatch.delenv("TLA_MCP_STATE_DIR", raising=False)
        assert toolchain.state_dir() == Path.home() / ".local" / "share" / "tla-mcp"


class TestDiscoverToolchain:
    def test_no_java_no_jar(self, tmp_path, monkeypatch):
        monkeypatch.delenv("TLA_MCP_JAVA", raising=False)
        monkeypatch.delenv("TLA_MCP_JAR", raising=False)
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(toolchain.shutil, "which", lambda _: None)
        tc, errors = toolchain.discover_toolchain()
        assert tc is None
        assert len(errors) == 2
        assert any("java executable not found" in e for e in errors)
        assert any("tla2tools jar not found" in e for e in errors)

    def test_java_from_env_jar_from_env(self, tmp_path, monkeypatch):
        jar = tmp_path / "tla2tools.jar"
        jar.write_bytes(b"")
        monkeypatch.setenv("TLA_MCP_JAVA", "/opt/jdk/bin/java")
        monkeypatch.setenv("TLA_MCP_JAR", str(jar))
        monkeypatch.delenv("TLA_MCP_JAVA_OPTS", raising=False)
        monkeypatch.delenv("TLA_MCP_TIMEOUT", raising=False)
        tc, errors = toolchain.discover_toolchain()
        assert errors == []
        assert tc is not None
        assert tc.java == "/opt/jdk/bin/java"
        assert tc.jar == jar
        assert tc.java_opts == ("-Xmx8g",)
        assert tc.timeout_s == toolchain.DEFAULT_TIMEOUT_S
        assert tc.toolchain_id == "tla2tools-1.7.4"

    def test_java_opts_split_on_whitespace(self, tmp_path, monkeypatch):
        jar = tmp_path / "t.jar"
        jar.write_bytes(b"")
        monkeypatch.setenv("TLA_MCP_JAVA", "java")
        monkeypatch.setenv("TLA_MCP_JAR", str(jar))
        monkeypatch.setenv("TLA_MCP_JAVA_OPTS", "-Xmx4g  -XX:+UseG1GC")
        tc, errors = toolchain.discover_toolchain()
        assert errors == []
        assert tc is not None
        assert tc.java_opts == ("-Xmx4g", "-XX:+UseG1GC")

    @pytest.mark.parametrize("bad", ["abc", "-5", "0"])
    def test_invalid_timeout_fails_discovery(self, tmp_path, monkeypatch, bad):
        jar = tmp_path / "t.jar"
        jar.write_bytes(b"")
        monkeypatch.setenv("TLA_MCP_JAVA", "java")
        monkeypatch.setenv("TLA_MCP_JAR", str(jar))
        monkeypatch.setenv("TLA_MCP_TIMEOUT", bad)
        tc, errors = toolchain.discover_toolchain()
        assert tc is None
        assert len(errors) == 1
        assert "TLA_MCP_TIMEOUT must be a positive number of seconds" in errors[0]
        assert repr(bad) in errors[0]

    def test_valid_timeout(self, tmp_path, monkeypatch):
        jar = tmp_path / "t.jar"
        jar.write_bytes(b"")
        monkeypatch.setenv("TLA_MCP_JAVA", "java")
        monkeypatch.setenv("TLA_MCP_JAR", str(jar))
        monkeypatch.setenv("TLA_MCP_TIMEOUT", "42.5")
        tc, errors = toolchain.discover_toolchain()
        assert errors == []
        assert tc is not None
        assert tc.timeout_s == 42.5


class TestEnsureRuntimeDirs:
    def test_creates_layout(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        root = toolchain.ensure_runtime_dirs()
        assert root == tmp_path / "state"
        for sub in ("toolchain", "run", "stdlib", "cache"):
            assert (root / sub).is_dir()


class TestStandardModules:
    def _fake_jar(self, tmp_path: Path) -> Path:
        jar = tmp_path / "fake.jar"
        with zipfile.ZipFile(jar, "w") as zf:
            zf.writestr("tla2sany/StandardModules/Naturals.tla", "---- MODULE Naturals ----\n")
            zf.writestr("tla2sany/StandardModules/FiniteSets.tla", "---- MODULE FiniteSets ----\n")
            zf.writestr("tla2sany/StandardModules/readme.txt", "not a module")
            zf.writestr("elsewhere/Naturals.tla", "wrong directory")
        return jar

    def test_names_and_source(self, tmp_path):
        jar = self._fake_jar(tmp_path)
        assert toolchain.standard_module_names(jar) == frozenset({"Naturals", "FiniteSets"})
        assert toolchain.standard_module_source(jar, "Naturals") == "---- MODULE Naturals ----\n"
        assert toolchain.standard_module_source(jar, "Missing") is None

    def test_bad_zip_is_swallowed(self, tmp_path):
        jar = tmp_path / "junk.jar"
        jar.write_bytes(JUNK_ZIP)
        assert toolchain.standard_module_names(jar) == frozenset()
        assert toolchain.standard_module_source(jar, "Naturals") is None

    def test_missing_file_is_swallowed(self, tmp_path):
        assert toolchain.standard_module_names(tmp_path / "nope.jar") == frozenset()
        assert toolchain.standard_module_source(tmp_path / "nope.jar", "Naturals") is None


class TestCommands:
    def test_analysis_command(self):
        tc = Toolchain(java="/j/bin/java", jar=Path("/j/t.jar"), java_opts=("-Xmx8g",))
        cmd = toolchain.analysis_command(tc, Path("/s/E.tla"), (Path("/inc1"), Path("/inc2")))
        assert cmd == [
            "/j/bin/java",
            "-Xmx8g",
            "-cp",
            "/j/t.jar",
            "tla2sany.xml.XMLExporter",
            "-o",
            "-t",
            "-I",
            "/inc1",
            "-I",
            "/inc2",
            "/s/E.tla",
        ]

    def test_check_command_with_includes(self):
        tc = Toolchain(java="/j/bin/java", jar=Path("/j/t.jar"), java_opts=("-Xmx8g",))
        cmd = toolchain.check_command(tc, Path("/s/E.tla"), (Path("/inc1"), Path("/inc2")))
        assert cmd[:2] == ["/j/bin/java", "-Xmx8g"]
        assert f"-D{toolchain.TLA_LIBRARY_PROPERTY}=/inc1{os.pathsep}/inc2" in cmd
        assert cmd[-4:] == ["-cp", "/j/t.jar", "tla2sany.SANY", "/s/E.tla"]

    def test_check_command_without_includes_has_no_d_flag(self):
        tc = Toolchain(java="/j/bin/java", jar=Path("/j/t.jar"))
        cmd = toolchain.check_command(tc, Path("/s/E.tla"), ())
        assert not any(a.startswith("-D") for a in cmd)


class TestStageStdlib:
    def test_copies_packaged_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "TLAPS.tla").write_text("---- MODULE TLAPS ----\n")
        monkeypatch.setattr(toolchain, "packaged_data_dir", lambda: pkg)
        stdlib, warnings = toolchain.stage_stdlib()
        assert warnings == []
        assert (stdlib / "TLAPS.tla").read_text() == "---- MODULE TLAPS ----\n"

    def test_existing_modified_file_is_kept(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "TLAPS.tla").write_text("bundled\n")
        monkeypatch.setattr(toolchain, "packaged_data_dir", lambda: pkg)
        stdlib, _ = toolchain.stage_stdlib()
        (stdlib / "TLAPS.tla").write_text("user edited\n")
        _, warnings = toolchain.stage_stdlib()
        assert len(warnings) == 1
        assert "differs" in warnings[0]
        assert (stdlib / "TLAPS.tla").read_text() == "user edited\n"

    def test_missing_packaged_file_warns(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TLA_MCP_STATE_DIR", str(tmp_path / "state"))
        empty = tmp_path / "empty"
        empty.mkdir()
        monkeypatch.setattr(toolchain, "packaged_data_dir", lambda: empty)
        stdlib, warnings = toolchain.stage_stdlib()
        assert len(warnings) == 1
        assert "TLAPS.tla" in warnings[0]
        assert stdlib.is_dir()


class TestRunProcess:
    """Real subprocess runs using the test interpreter — no JVM needed."""

    def test_capture_mode_stdout_and_ok(self):
        out = toolchain.run_process(_tc(), [sys.executable, "-c", "print('hello')"])
        assert out.status is Status.OK
        assert "hello" in out.stdout_tail
        assert out.output_bytes > 0
        assert out.returncode == 0
        assert out.command == (sys.executable, "-c", "print('hello')")

    def test_capture_mode_silent_success_is_ok(self):
        # SANY check mode: no output on success must not be a TOOL_ERROR.
        out = toolchain.run_process(_tc(), [sys.executable, "-c", "pass"])
        assert out.status is Status.OK
        assert out.output_bytes == 0

    def test_stdout_path_mode(self, tmp_path):
        xml = tmp_path / "out.xml"
        out = toolchain.run_process(_tc(), [sys.executable, "-c", "print('<xml/>')"], stdout_path=xml)
        assert out.status is Status.OK
        assert xml.read_text().strip() == "<xml/>"
        assert out.output_bytes == xml.stat().st_size
        assert out.stdout_tail == ""  # redirected, not captured

    def test_semantic_marker_classified(self):
        code = "import sys; sys.stderr.write('Semantic Error: Unbound symbol foo'); sys.exit(1)"
        out = toolchain.run_process(_tc(), [sys.executable, "-c", code])
        assert out.status is Status.SEMANTIC_ERROR
        assert "Unbound symbol" in out.error_markers
        assert out.returncode == 1

    def test_timeout_classified(self):
        out = toolchain.run_process(_tc(timeout_s=0.3), [sys.executable, "-c", "import time; time.sleep(5)"])
        assert out.status is Status.TIMEOUT
        assert out.returncode is None

    def test_unlaunchable_command(self, tmp_path):
        out = toolchain.run_process(_tc(), [str(tmp_path / "no-such-binary")])
        assert out.status is Status.TOOL_ERROR
        assert out.returncode is None
        assert "failed to launch" in out.stderr_tail