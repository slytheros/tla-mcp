# TLA+ MCP Server

A standalone, local-first TLA+ development server that provides reliable semantic navigation, proof discovery, model checking and proof management to agents and CLI users.

## Overview

The local CLI and MCP server support symbol lookup, explicit theorem citation tracking, dependency analysis, impact assessment, source-level proof context and heuristic lemma discovery. Later releases add model checking and evidence management.

## Architecture

The server follows a clean architecture pattern:
- **Domain layer**: Immutable types, semantic identity, and provenance tracking
- **Application layer**: Workspace, indexing, query, and verification policies
- **Adapter layer**: SANY graph extraction, SQLite storage, TLC/TLAPS integration
- **Interface layer**: CLI commands and MCP tool endpoints

## Technology Stack

- Python 3.12+
- Official MCP Python SDK (2.x series)
- Java 17 with tla2tools.jar 1.7.4
- SQLite with FTS5 for semantic indexing
- pytest for testing, Ruff for linting

## Quick Start

Install with `uv sync --locked`. Configure the approved workspace, Java 17 executable and pinned JAR, then build its semantic index. Run these commands in Bash from this repository.

```bash
args=(--workspace /path/to/project --java /usr/bin/java \
      --tla2tools-jar "$PWD/tools/tla2tools.jar" --enable-execution)
uv run --locked tla-mcp "${args[@]}" index
uv run --locked tla-mcp "${args[@]}" search MyOperator
uv run --locked tla-mcp "${args[@]}" definition 'MyModule!MyOperator'
uv run --locked tla-mcp "${args[@]}" proof-context 'MyModule!MyTheorem'
uv run --locked tla-mcp "${args[@]}" find-lemmas 'MyOperator'
uv run --locked tla-mcp "${args[@]}" serve
```

Use the same approved launch settings for the CLI and MCP client. See [CLI and MCP tools](docs/mcp-tools.md) for all commands, server setup, and the JSON contract.

Run the regression suite with `uv run --locked pytest` and lint with `uv run --locked ruff check .`. To require the live semantic fixtures, set `TLA_MCP_JAR="$PWD/tools/tla2tools.jar"` and `TLA_MCP_REQUIRE_TOOLCHAIN=1`.

## Development Status

**R1 (Semantic Navigation)** provides workspace indexing, symbol search, definition lookup, direct references, bounded dependency and impact traversal, and explicit snapshot freshness and coverage via CLI or local stdio MCP. R0's [trial report](docs/r0-trial-final-report.md) documents frontend limitations, including unsupported proof visibility and nested instance cases. **R2 in progress** adds source-level proof context and candidate lemma discovery. Actual obligation context, TLC/TLAPS verification jobs and evidence belong to R3.

The [SANY graph helper](docs/configuration.md#direct-sany-graph-helper) reads declarations, references, proof steps and substitutions through the Java API. The pinned SlytherOS interaction smoke suite checks navigation through CLI and MCP. The [navigation benchmark](docs/benchmark.md) measures six product suites, checks the source oracle and records replay inputs. The paired agent pilot requires an approved execution budget.

For detailed implementation plans and architecture decisions, see:
- `docs/design.md` - System architecture and design principles
- `docs/decisions/` - Architectural decision records
- `PLAN.md` - Complete implementation roadmap

## License

This project is licensed under the Apache License 2.0 - see the LICENSE file for details.
