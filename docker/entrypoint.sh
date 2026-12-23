#!/bin/bash
set -e

# TLA+ MCP Server R0 Feasibility Trial Entrypoint
# This script sets up the environment and runs the feasibility tests

echo "=== TLA+ MCP Server R0 Feasibility Trial Environment ==="
echo ""
echo "Java Version:"
java -version 2>&1
echo ""
echo "TLA+ Tools:"
if [ -f /opt/tla/tla2tools.jar ]; then
    ls -lh /opt/tla/tla2tools.jar
else
    echo "WARNING: tla2tools.jar not found"
fi
echo ""

# Set environment variables for toolchain discovery
export TLA_MCP_JAVA_HOME="/usr/lib/jvm/java-17-openjdk-amd64"
export TLA_MCP_TOOLS_JAR="/opt/tla/tla2tools.jar"
export TLA_MCP_STATE_DIR="/workspace/.tla-mcp-state"

echo "Environment Variables:"
echo "  TLA_MCP_JAVA_HOME=$TLA_MCP_JAVA_HOME"
echo "  TLA_MCP_TOOLS_JAR=$TLA_MCP_TOOLS_JAR"
echo "  TLA_MCP_STATE_DIR=$TLA_MCP_STATE_DIR"
echo ""

# Create state directory
mkdir -p "$TLA_MCP_STATE_DIR"

# If command provided, run it
if [ $# -gt 0 ]; then
    echo "Running command: $@"
    exec "$@"
else
    echo "No command provided. Starting bash shell."
    exec /bin/bash
fi