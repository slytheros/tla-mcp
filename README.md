# TLA+ MCP Server

A standalone, local-first TLA+ development server that provides reliable semantic navigation, proof discovery, model checking and proof management to agents and CLI users.

## Overview

This project delivers a Python-based MCP (Model Context Protocol) server for TLA+ specifications with:
- **Semantic navigation**: Symbol lookup, dependency analysis, and impact assessment
- **Proof discovery**: Theorem citation tracking and proof context recovery  
- **Model checking integration**: TLC verification with result classification
- **Evidence management**: Freshness tracking and project policy integration

## Architecture

The server follows a clean architecture pattern:
- **Domain layer**: Immutable types, semantic identity, and provenance tracking
- **Application layer**: Workspace, indexing, query, and verification policies
- **Adapter layer**: SANY XML parsing, SQLite storage, TLC/TLAPS integration
- **Interface layer**: CLI commands and MCP tool endpoints

## Technology Stack

- Python 3.12+
- Official MCP Python SDK (2.x series)
- Java 17 with tla2tools.jar 1.7.4
- SQLite with FTS5 for semantic indexing
- pytest for testing, Ruff for linting

## Quick Start

```bash
# Install dependencies
uv sync

# Run tests
uv run pytest

# Analyze a TLA+ specification
uv run tla-mcp --workspace /path/to/project index
```

## Development Status

This project is currently in **R0 (Research & Feasibility)** phase, validating the semantic extraction approach using SANY's XML exporter.

For detailed implementation plans and architecture decisions, see:
- `docs/design.md` - System architecture and design principles
- `docs/decisions/` - Architectural decision records
- `PLAN.md` - Complete implementation roadmap

## License

This project is licensed under the Apache License 2.0 - see the LICENSE file for details.
