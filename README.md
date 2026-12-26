# TLA+ MCP Server

A standalone, local-first TLA+ development server that provides reliable semantic navigation, proof discovery, model checking and proof management to agents and CLI users.

## Overview

The local CLI and MCP server support symbol lookup, explicit theorem citations, dependency and impact analysis, source-level proof context and heuristic lemma discovery. Linux verification workers run TLC and TLAPM jobs and retain evidence tied to the input snapshot.

## Architecture

The server follows a clean architecture pattern:
- **Domain layer**: Immutable types, semantic identity, and provenance tracking
- **Application layer**: Workspace, indexing, query, and verification policies
- **Adapter layer**: SANY graph extraction, SQLite storage, TLC/TLAPS integration
- **Interface layer**: CLI commands and MCP tool endpoints

## Technology Stack

- Linux x86-64 with Python 3.12+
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

Try the [reservations model](examples/reservations) with `definition 'Reservations!Desk!Available'` or the [permissions proof](examples/permissions) with `proof-context 'Permissions!<2>2'`. Use the example directory as `--workspace`.

For a clean installation, build the distribution and install the wheel into a new environment. Supply Java and the JAR separately.

```sh
uv build
uv venv --python 3.12 /tmp/tla-mcp-env
uv pip install --python /tmp/tla-mcp-env/bin/python dist/tla_mcp-0.1.0-py3-none-any.whl
/tmp/tla-mcp-env/bin/tla-mcp --help
```

Run the regression suite with `uv run --locked pytest -v` and lint with `uv run --locked ruff check .`. See [compatibility and limits](docs/compatibility.md) for the tested toolchains and live test settings.

## Development Status

The [SANY graph helper](docs/configuration.md#direct-sany-graph-helper) reads declarations, references, proof steps and substitutions through the Java API. The [SlytherOS benchmark](docs/benchmark.md) covers six product suites, incremental edits and project verification controls. The paired agent pilot is deferred.

For detailed implementation plans and architecture decisions, see:
- `docs/design.md` - System architecture and design principles
- `docs/decisions/` - Architectural decision records
- `PLAN.md` - Complete implementation roadmap

## License

This project is licensed under the Apache License 2.0 - see the LICENSE file for details.
