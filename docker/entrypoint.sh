#!/bin/bash
set -eu
export TLA_MCP_JAVA="${TLA_MCP_JAVA:-/usr/lib/jvm/java-17-openjdk-amd64/bin/java}"
export TLA_MCP_JAR="${TLA_MCP_JAR:-/opt/tla/tla2tools.jar}"
export TLA_MCP_STATE_DIR="${TLA_MCP_STATE_DIR:-/tmp/tla-mcp-state}"
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-/tmp/tla-mcp-venv}"
export TLA_MCP_REQUIRE_TOOLCHAIN=1
if [ "$#" -eq 0 ]; then
    set -- uv run --locked pytest tests/integration/test_sany_feasibility.py -v
fi
exec "$@"
