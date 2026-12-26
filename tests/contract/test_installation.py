"""Exercise the built distribution from outside the source tree."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def installed(tmp_path_factory):
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("Install uv to build and test the distribution")
    root = tmp_path_factory.mktemp("distribution")
    venv = root / "clean"
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(venv)}
    env.pop("VIRTUAL_ENV", None)
    env.pop("PYTHONPATH", None)

    def build(*args):
        subprocess.run([uv, *args], cwd=REPO, env=env, check=True, timeout=180)

    build("build", "--out-dir", root)
    wheel, = root.glob("*.whl")
    archive, = root.glob("*.tar.gz")
    assert archive.stat().st_size
    build("sync", "--locked", "--no-dev", "--no-install-project", "--python", sys.executable)
    binaries = venv / ("Scripts" if os.name == "nt" else "bin")
    python = binaries / ("python.exe" if os.name == "nt" else "python")
    build("pip", "install", "--python", python, wheel)
    build("pip", "check", "--python", python)
    origin = subprocess.check_output([python, "-I", "-c", "import tla_mcp; print(tla_mcp.__file__)"],
                                     cwd=root, text=True)
    assert Path(origin.strip()).is_relative_to(venv)
    return binaries / ("tla-mcp.exe" if os.name == "nt" else "tla-mcp")


def cli(command, *args):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    output = subprocess.check_output([*command, *args], cwd=Path(command[2]).parent, text=True, timeout=60, env=env)
    return json.loads(output)


def test_clean_cli_and_stdio_discovery(installed, tmp_path):
    workspace = tmp_path / "Project α"
    shutil.copytree(REPO / "examples/permissions", workspace)
    command = [str(installed), "--workspace", str(workspace), "--enable-execution"]
    indexed = cli(command, "index")
    assert indexed["completeness"] == "unavailable"
    assert any(d["code"] == "frontend_unavailable" for d in indexed["diagnostics"])
    for tool in ("sany", "tlapm"):
        job, = cli(command, "submit-verification", tool, "checks/Permissions.tla")["items"]
        assert job["result"]["outcome"] == "unavailable"

    async def discover():
        params = StdioServerParameters(command=command[0], args=[*command[1:], "serve"], cwd=tmp_path)
        async with Client(stdio_client(params), mode="legacy", read_timeout_seconds=30) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert len(tools) == 15
            assert {"workspace_status", "refresh_index", "get_proof_context", "cancel_job",
                    "get_evidence"} <= tools.keys()
            assert all("schema_version" in tool.output_schema["properties"] for tool in tools.values())
            status = await client.call_tool("workspace_status", {})
            assert not status.is_error
            assert status.structured_content == cli(command, "status")

    asyncio.run(discover())


@pytest.mark.parametrize("example", ["reservations", "permissions"])
def test_installed_projects(installed, tmp_path, example):
    java = shutil.which(os.environ.get("TLA_MCP_JAVA", "java"))
    jar = os.environ.get("TLA_MCP_JAR")
    if not java or not jar:
        if os.environ.get("TLA_MCP_REQUIRE_TOOLCHAIN") == "1":
            pytest.fail("Java and TLA_MCP_JAR required")
        pytest.skip("Set TLA_MCP_JAR and provide Java for the live examples")
    workspace = tmp_path / "Project α"
    shutil.copytree(REPO / "examples" / example, workspace)
    command = [str(installed), "--workspace", str(workspace), "--state-dir", "index data", "--enable-execution",
               "--java", str(Path(java).resolve()), "--tla2tools-jar", str(Path(jar).resolve())]
    indexed = cli(command, "index")
    assert indexed["snapshot_id"] and not indexed["stale"]
    assert not [d for d in indexed["diagnostics"] if d["severity"] == "error"]
    if example == "reservations":
        rule, = cli(command, "definition", "Capacity!Available")["items"]
        assert rule["span"]["path"] == "policies/Capacity.tla"
        edges = cli(command, "dependencies", "Reservations!Reserve", "--depth", "1")["items"]
        assert any(edge["target"]["qualified_name"] == "Reservations!Desk!Available" for edge in edges)
    else:
        rule, = cli(command, "definition", "Access!Allowed")["items"]
        assert rule["span"]["path"] == "shared/rules/Access.tla"
        context = cli(command, "proof-context", "Permissions!<2>2")["items"]
        assert [(i["role"], i["symbol"]["qualified_name"]) for i in context if i["role"] in
                {"parent", "ancestor", "citation"}] == [
            ("parent", "Permissions!<1>1"), ("ancestor", "Permissions!RequiresGrant"),
            ("citation", "Permissions!<2>1"),
        ]


def test_unsupported_configuration(installed, tmp_path):
    workspace = tmp_path / "Project"
    shutil.copytree(REPO / "examples/permissions", workspace)
    command = [str(installed), "--workspace", str(workspace), "--enable-execution"]
    config = workspace / ".tla-mcp.toml"
    config.write_text("schema_version = 2\n")
    result = subprocess.run([*command, "status"], capture_output=True, text=True, check=False)
    assert result.returncode == 1 and "Unsupported workspace configuration schema_version" in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="Executable script simulates a Java helper")
def test_unsupported_helper_version(installed, tmp_path):
    workspace = tmp_path / "Project"
    shutil.copytree(REPO / "examples/permissions", workspace)
    command = [str(installed), "--workspace", str(workspace), "--enable-execution"]
    # A helper from another protocol version must never publish a successful analysis.
    helper = tmp_path / "helper.jar"
    helper.touch()
    java = tmp_path / "java"
    java.write_text(f"#!{sys.executable}\nimport sys, pathlib\n"
                    "pathlib.Path(sys.argv[-1]).write_text('sany-graph-99\\tPermissions\\n')\n")
    java.chmod(0o700)
    indexed = cli(command, "--java", str(java), "--tla2tools-jar", str(helper), "--sany-helper", str(helper), "index")
    assert indexed["completeness"] == "unavailable"
    assert any(d["code"] == "frontend_unavailable" and "Unsupported SANY graph header" in d["message"]
               for d in indexed["diagnostics"])
