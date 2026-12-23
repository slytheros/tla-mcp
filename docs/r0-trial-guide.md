# R0 Feasibility Trial - Execution Guide

This document describes how to execute the R0 (Research & Feasibility) trial as specified in Task 0 of the implementation plan.

## Overview

The R0 trial validates that SANY's XML exporter can provide the semantic information required for:
- Symbol identity preservation across modules
- Instance substitution accuracy
- Proof structure extraction
- Source location fidelity
- Memory efficiency on large specifications

## Prerequisites

### Required Software

1. **Java 17** (OpenJDK or Oracle)
   ```bash
   java -version  # Should show version 17.x.x
   ```

2. **tla2tools.jar 1.7.4**
   - Download from: https://github.com/tlaplus/tlaplus/releases
   - Or use the automated download script (see below)

3. **Python 3.12+** with uv package manager
   ```bash
   uv --version
   ```

### Environment Setup

The trial expects these environment variables (optional, for custom paths):

```bash
export TLA_MCP_JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
export TLA_MCP_TOOLS_JAR=/path/to/tla2tools.jar
export TLA_MCP_STATE_DIR=/path/to/state/directory
```

## Execution Methods

### Method 1: Automated Trial Script (Recommended)

Run the complete trial with automated reporting:

```bash
cd /home/slytheros/checkouts/tla-mcp
python3 scripts/run_r0_trial.py
```

This script will:
1. Check toolchain availability
2. Run all feasibility tests (bounded to 90 minutes)
3. Generate a comprehensive trial report in `.r0-trial-results/`
4. Display summary statistics

### Method 2: Docker Container (Rootless)

Build and run the trial in a rootless Docker container:

```bash
# Build the image
docker build -t tla-mcp-r0-trial:latest -f docker/Dockerfile .

# Run the trial (mount project directory)
docker run --rm -it \
  -v $(pwd):/workspace \
  -e TLA_MCP_TOOLS_JAR=/opt/tla/tla2tools.jar \
  tla-mcp-r0-trial:latest \
  python3 scripts/run_r0_trial.py
```

**Note:** The Docker build may take several minutes as it downloads Java and dependencies.

### Method 3: Manual Execution

Run tests directly with pytest:

```bash
# Sync dependencies
uv sync --locked

# Set environment variables
export TLA_MCP_TOOLS_JAR=/path/to/tla2tools.jar

# Run feasibility tests
uv run --locked pytest tests/integration/test_sany_feasibility.py -v --tb=short
```