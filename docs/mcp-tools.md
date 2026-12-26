# CLI and MCP tools

The CLI and stdio MCP server use the same semantic index, queries and verification jobs. Start each process with one approved workspace and its toolchain configuration. The server exposes thirteen tools and writes JSON-RPC messages to stdout. Logs use stderr.

## Launch configuration

Install the locked Python environment with `uv sync --locked`. Use Java 17 and the pinned tla2tools 1.7.4 JAR for the reference toolchain. Pass absolute paths to the approved Java executable and JAR and explicitly enable local execution. Run the following commands in Bash from the repository root.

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
uv run --locked tla-mcp "${args[@]}" proof-context 'ReceiveChronologyProof!PreserveChronology'
uv run --locked tla-mcp "${args[@]}" find-lemmas 'SupplyEpisode /\ Next'
```

The CLI prints one JSON object per successful command and exits nonzero for invalid requests. The `index` command displays progress on stderr when attached to a terminal, including the number of processed modules, elapsed time, estimated remaining analysis time and the current indexing phase. Read the `completeness` field and diagnostics when assessing an index refresh or query. A completed refresh may publish partial or unavailable coverage.

To use the [direct SANY graph helper](configuration.md#direct-sany-graph-helper), add `--sany-helper /opt/tla/sany-graph.jar` to the shared launch arguments before the command.

The state directory defaults to `.tla-mcp-state` within the workspace. Override it with `--state-dir`. The `--timeout-seconds`, `--memory-mib` and `--max-workers` options default to 120, 1024 and 1. Pass `--max-workers 4` before the `index` command to allow four concurrent SANY analyses. Each analysis uses its own JVM heap budget, so the combined Java heap limit is the worker count multiplied by `--memory-mib`. The optional [workspace configuration](configuration.md) can select source and library directories and narrow execution limits. Use the same launch arguments for all CLI commands and the MCP server so they share the same workspace configuration and database. Restart the server if project configuration changes. A server detects configuration changes before refresh and reports unavailable freshness for its old index until restarted.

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
| `get_proof_context` | `proof-context TARGET` | Recover the source-level context of a theorem or proof step |
| `find_lemmas` | `find-lemmas GOAL` | Rank candidate theorems for a formula or search text |

`workspace_status` and `refresh_index` take no tool arguments. The search tool requires `text`, the proof context tool requires `target`, and lemma discovery requires `goal`. The remaining query tools require `selector`. Selectors and proof targets accept an opaque symbol ID, an exact qualified name such as `Module!Operator`, or an unqualified name. Definition, graph and proof context queries return matching candidates with `ambiguous_selector` if the name is ambiguous. Select a candidate by ID or context before continuing.

All seven query tools accept these optional arguments, with corresponding CLI flags.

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

## Proof context

The target may be a theorem or a numbered proof step, for example `Example!<2>1`. Proof labels can repeat within a module, so use the opaque ID returned by definition lookup when a label is ambiguous.

The page's items contain a `role`, declaration `symbol`, `provenance`, optional source formula or hypothesis `text`, optional explicit semantic `edge`, and a `by_only` flag when available for the target.

- `target`, `parent`, `ancestor` and `child` describe the indexed proof hierarchy.
- `theorem_hypothesis` retains the authored ASSUME clause of the target or enclosing proof statements.
- `visible_hypothesis` lists preceding sibling steps within the enclosing scopes and preceding assumptions in the same source module. These are conservative source-level candidates.
- `citation` and `definition_expansion` expose direct resolved semantic edges, including occurrence locations when available.

Source excerpts come from the indexed generation. USE/HIDE, BY ONLY, proof rules, imported assumptions, substitutions and other implicit facts can change the actual obligation context. Pass a TLAPM `job_id` to include the corresponding obligations. Without matching evidence, the page reports `obligation_hypotheses_unavailable`.

## Candidate lemma discovery

Provide a formula or text such as `\A z \in S : P(z)`. Search spans the selected context or all indexed contexts when omitted. Results are indexed theorem declarations, with scores and match reasons. Context IDs identify the resolution scope of each candidate.

| Match reason | Weight |
| --- | --- |
| `normalized_formula` | 8 for identical formula tokens after conservative normalization |
| `exact_operators` | Up to 4, proportional to the fraction of a candidate formula's resolved operator names present in goal tokens |
| `formula_tokens` | Up to 3, proportional to the intersection over union of formula token sets |
| `fts_text` | 1 for any exact FTS word match in the indexed name, statement or comments |

The scores are summed. Formula normalization removes comments and whitespace, excludes proof justifications, and recognizes simple outer single-variable universal or existential quantifiers with renamed binders. Nested binding, substitutions and complex binding expressions require richer semantic features. The FTS signal may match text in a proof or comment. Candidate theorems without an authored formula may be found by FTS.

Results are ordered by descending score, then qualified name, context and symbol ID. Every candidate has `heuristic` provenance. Scores measure similarity. Applicability, visibility in a particular proof obligation and proof validity require further investigation.

## Verification jobs

The local Linux runner checks a workspace-relative `.tla` path with SANY, TLC or TLAPM. TLC also requires a workspace-relative `.cfg` path. Use the same launch arguments for submission and later commands. Named proof selections require a published index for the current snapshot.

```sh
uv run --locked tla-mcp "${args[@]}" submit-verification sany Counter.tla
uv run --locked tla-mcp "${args[@]}" submit-verification tlc Counter.tla --configuration Fail.cfg
uv run --locked tla-mcp "${args[@]}" get-job-status "$job_id"
uv run --locked tla-mcp "${args[@]}" get-counterexample "$job_id" --limit 50
uv run --locked tla-mcp "${args[@]}" cancel-job "$job_id"
```

The MCP tools are `submit_verification`, `get_job_status`, `get_counterexample`, `get_obligations` and `cancel_job`. Submit with `tool`, `target` and, for TLC, `configuration`. The optional `snapshot_id` must match the current workspace. Omit it to select the current snapshot. The runner checks the snapshot again before staging and verifies each staged file against its captured digest.

Read `items[0].job_id` from the submission response. The job record contains the request, state and result. The result is null while queued or running. A completed TLC job can report `passed` or `property_violated`. Check `result.outcome` for the verdict and `result.evidence` for the process exit code and trace length. Cancellation waits for cleanup and returns the existing state for terminal jobs.

Use `job_id` with the other tools. To continue a trace, send `next_cursor` as `cursor` with the same limit. Pages default to 50 states and allow up to 200. Large states may have a truncated preview. The private job directory under the approved state directory retains the complete trace in `trace.jsonl` when available, along with process logs. Temporary source files and TLC working files are removed after execution.

The runner reserves up to `max_workers` across active jobs and allows 32 waiting jobs by default. Requests can lower the approved timeout and JVM heap budget with `timeout_seconds` and `memory_mib` (CLI `--job-timeout-seconds` and `--job-memory-mib`). TLC accepts `workers` up to the approved maximum. The local runner enforces the Java heap limit, process timeout and process group cleanup. Projects requiring a total memory cap or filesystem and network isolation need a sandboxed project runner. Project acceptance and TLAPS proof evidence have separate policies.

### TLAPM proof jobs

Add `--tlapm /absolute/path/to/tlapm` and `--enable-execution` to the trusted launch arguments. Approve an installation with its libraries and backends. The native runner uses one worker and a shared time budget for capability detection and proving. The JVM heap setting applies to Java only.

```sh
uv run --locked tla-mcp "${args[@]}" index
uv run --locked tla-mcp "${args[@]}" submit-verification tlapm Example.tla --proof 'Example!Claim'
uv run --locked tla-mcp "${args[@]}" get-obligations "$job_id" --limit 50
uv run --locked tla-mcp "${args[@]}" proof-context 'Example!Claim' --job-id "$job_id"
```

For MCP, submit `tool="tlapm"` with the module path as `target` and an optional `proof`. Omit `proof` to check the module. Use a theorem or proof step name, qualified name or symbol ID to select a range. The runner resolves it in the target module's indexed context and rejects ambiguous names, imported declarations and ranges that share lines with another proof. A pass covers only the recorded selection. Imported proof obligations require separate jobs.

The runner checks TLAPM's supported flags and requests Toolbox v1 output with obligation text, fresh checks and fingerprints when available. A pass requires strict mode, a nonempty inventory, a successful terminal result for every obligation and a matching completion summary. Missing, omitted and empty selections report `incomplete`. Inspect `result.evidence` for the selected lines, counts, strict mode and report completeness. Reports above 16 MiB return a tool error and retain their raw logs.

`get_obligations` returns the original sequent and ordered backend attempts, including the printed hypotheses, method, reason, fingerprint and freshness. A failed attempt can precede a successful fallback. Use the same job and limit with `next_cursor` to continue. Large records return a preview marked `truncated`. The private job directory retains `stdout`, `stderr`, the capability probe logs and full records in `obligations.jsonl`.

With `job_id`, proof context defaults to the job's snapshot. Matching `obligation` items identify the job, obligation and final attempt. Their hypotheses come from the actual TLAPM sequent. Source hypotheses retain their conservative provenance. An explicit snapshot must match the job.
