# R1 CLI and MCP tools

The CLI and stdio MCP server use the same semantic index and query operations. Start each process with one approved workspace and its toolchain configuration. The server exposes seven tools and writes JSON-RPC messages to stdout. Logs use stderr.

## Launch configuration

Install the locked Python environment with `uv sync --locked`. Use Java 17 and the pinned tla2tools 1.7.4 JAR for the reference toolchain. Pass absolute paths to the approved Java executable and JAR and explicitly enable SANY execution. Run the following commands in Bash from the repository root.

```sh
args=(--workspace /path/to/project --java /usr/bin/java \
      --tla2tools-jar "$PWD/tools/tla2tools.jar" --enable-execution)
uv run --locked tla-mcp "${args[@]}" index
uv run --locked tla-mcp "${args[@]}" status
uv run --locked tla-mcp "${args[@]}" search PreserveChronology
uv run --locked tla-mcp "${args[@]}" definition 'ReceiveChronologyProof!PreserveChronology'
uv run --locked tla-mcp "${args[@]}" dependencies 'ReceiveChronologyProof!PreserveChronology' --depth 2
uv run --locked tla-mcp "${args[@]}" references 'ReceiveChronologyProof!PreserveChronology'
uv run --locked tla-mcp "${args[@]}" impact 'ReceiveChronologyProof!PreserveChronology'
```

The CLI prints one JSON object per successful command and exits nonzero for invalid requests. Read the `completeness` field and diagnostics when assessing an index refresh or query. A completed refresh may publish partial or unavailable coverage.

The state directory defaults to `.tla-mcp-state` within the workspace. Override it with `--state-dir`; `--timeout-seconds` and `--memory-mib` default to 120 and 1024. The optional [workspace configuration](configuration.md) can select source and library directories and narrow execution limits. Use the same launch arguments for all CLI commands and the MCP server so they share the same workspace configuration and database. Restart the server if project configuration changes. A server detects configuration changes before refresh and reports unavailable freshness for its old index until restarted.

For an MCP host, configure a stdio server using an absolute installed `tla-mcp` command. The following is an example configuration.

```json
{
  "mcpServers": {
    "tla": {
      "command": "/path/to/tla-mcp/.venv/bin/tla-mcp",
      "args": [
        "--workspace", "/path/to/project",
        "--java", "/usr/bin/java",
        "--tla2tools-jar", "/path/to/tla-mcp/tools/tla2tools.jar",
        "--enable-execution", "serve"
      ]
    }
  }
}
```

Tool arguments select data from the launch-approved workspace. Execution is disabled by default and requires `--enable-execution` plus configured tool paths. R1 executes the SANY semantic frontend locally. The index and private analysis directories are located in the approved state directory.

## Tools

| MCP tool | CLI command | Purpose |
| --- | --- | --- |
| `workspace_status` | `status` | Inspect index availability, coverage and freshness |
| `refresh_index` | `index` | Publish a new or improved semantic index |
| `search_symbols` | `search TEXT` | Search names, statements and comments |
| `get_definition` | `definition SELECTOR` | Resolve definitions and source spans |
| `get_references` | `references SELECTOR` | Find direct incoming references and semantic relationships, excluding structural containment |
| `get_dependencies` | `dependencies SELECTOR` | Traverse forward dependencies |
| `analyse_impact` | `impact SELECTOR` | Traverse reverse dependencies |

`workspace_status` and `refresh_index` take no tool arguments. The search tool requires `text`; the other query tools require `selector`. Selectors accept an opaque symbol ID, an exact qualified name such as `Module!Operator`, or an unqualified name. Definitions and graph queries return matching candidates with `ambiguous_selector` if the name is ambiguous. Select a candidate by ID or context before continuing.

All five query tools accept these optional arguments, with corresponding CLI flags.

| Argument | CLI flag | Meaning |
| --- | --- | --- |
| `snapshot_id` | `--snapshot-id` | Select a historical snapshot. Defaults to the published head. |
| `context_id` | `--context-id` | Select a resolution context. Graph traversal follows the uniquely selected symbol's context. |
| `limit` | `--limit` | Page size, 1–200, default 50 |
| `cursor` | `--cursor` | Opaque continuation token from the preceding page |

Dependencies and impact also accept `depth` (`--depth`), 1–8, default 2. References are always direct. Continue a paginated result using the same tool, snapshot, selector or text, context and bounds. A change in coverage for that snapshot also invalidates its cursors.

## Versioned result envelope

Structured MCP content and JSON text fallback contain the same payload as the CLI. Each payload contains these fields.

- `schema_version` (1), `workspace_id`, `snapshot_id`, and `current_snapshot_id`. A missing index has a null `snapshot_id`; an unavailable current capture has a null `current_snapshot_id`.
- `completeness` (`complete`, `partial`, `unavailable`), `context_ids`, and `context_coverage` (pairs of context ID and coverage). Completeness applies to the indexed scope.
- `stale`, which is true if indexed and current input identities differ, false if they match, and null if either is unavailable. Diagnostics report stale or unavailable freshness. Historical and stale pages retain their indexed data.
- `items`, which contain symbol records (including `id`, `qualified_name`, declaration span and context) for search, definition and ambiguous graph selections. Graph items contain `edge`, `source`, `target` and `distance`. Status and refresh items describe published contexts with their root-module paths, or discovered contexts before the first index.
- `diagnostics`, `next_cursor`, `page_truncated` and `depth_truncated`. Page and traversal limits are independent of semantic coverage.

The frontend records source locations as one-based lines and columns with exclusive end positions. Graph edges retain their semantic kind, provenance and occurrence-span precision. R1 includes explicit proof citations and definition expansion, with conservative dependency implications identified separately. See [configuration and navigation](configuration.md#semantic-navigation) for the detailed graph semantics.

R1 has no proof context or candidate lemma discovery, TLC/TLAPS jobs, obligation evidence or project verification integration. The pinned SlytherOS interaction smoke tests cover semantic navigation. Full product-suite and paired-agent benchmarking is planned for R2.
