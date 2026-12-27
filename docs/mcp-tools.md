# CLI and MCP tools

The CLI and stdio MCP server use the same semantic index, queries and verification jobs. Start each process with one approved workspace and its toolchain configuration. The server exposes fifteen tools and writes JSON-RPC messages to stdout. Logs use stderr.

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

`workspace_status` accepts an optional `snapshot_id`. With no arguments, `refresh_index` refreshes the workspace. Pass `module` to prioritize a workspace-relative TLA+ file. The search tool requires `text`, the proof context tool requires `target`, and lemma discovery requires `goal`. The remaining query tools require `selector`. Selectors and proof targets accept an opaque symbol ID, an exact qualified name such as `Module!Operator`, or an unqualified name. Definition, graph and proof context queries return matching candidates with `ambiguous_selector` if the name is ambiguous. Select a candidate by ID or context before continuing.

All seven query tools accept these optional arguments, with corresponding CLI flags.

| Argument | CLI flag | Meaning |
| --- | --- | --- |
| `snapshot_id` | `--snapshot-id` | Select a historical snapshot. Defaults to the published head. |
| `context_id` | `--context-id` | Select a resolution context. Graph traversal follows the uniquely selected symbol's context. |
| `limit` | `--limit` | Page size, 1–200, default 50 |
| `cursor` | `--cursor` | Opaque continuation token from the preceding page |

Dependencies and impact also accept `depth` (`--depth`), 1–8, default 2. References are always direct. Continue a paginated result using the same tool, snapshot, selector or text, context and bounds. A change in coverage or in the snapshots supplying live matches invalidates the cursor. Restart the search after publication.

Search ranks exact qualified names first, then exact short names, then their case-insensitive matches in the same order. Name prefixes precede qualified-name substrings and other text matches. Ties sort by qualified name, context ID and symbol ID before pagination. For a retry of the same snapshot, publication prefers complete over partial over unavailable coverage per context, then the higher analysis version. Ties retain the existing batch.

For direct dependencies, set `depth=1` and optionally `edge_kind` (`--edge-kind`) to `cites`, `expands` or `references`. This filters the graph before pagination and scopes the coverage claim to that relationship. Include the same filter when continuing a page.

Search, definition, references, dependencies and impact accept `concise=true` (`--concise`). This retains the result items, context IDs, freshness, query coverage, limits and actionable query diagnostics. It omits the detailed context counters and routine frontend diagnostics. Use workspace status for the full diagnostics.

For example, to inspect the direct citations in one resolution context, use the shared launch arguments and the context ID from workspace status.

```sh
uv run --locked tla-mcp "${args[@]}" dependencies 'ReceiveChronologyProof!PreserveChronology' \
  --context-id "$context_id" --depth 1 --edge-kind cites --concise
```

## Incremental refresh and pinned reviews

With local execution enabled, the first live MCP query that sees a change queues a background refresh. The query returns the best available results with freshness warnings. Repeated queries share the work. An explicit request takes priority at the next analysis boundary. Use `workspace_status` to check progress. The CLI runs refreshes explicitly.

For example, after editing `Proof.tla` and its caller, search for the new theorem. If the result is empty, check `absence` and `module_freshness`. To prioritize the proof, call `refresh_index` with `{"module":"Proof.tla"}` or run the CLI command below.

```sh
uv run --locked tla-mcp "${args[@]}" index --module Proof.tla
```

The server publishes the requested proof, changed imports and affected dependents together. A partial snapshot can have other changed contexts pending. Live searches include the last indexed matches for those contexts, marked stale. The next live query queues remaining work if necessary. A full refresh also completes pending analysis.

Pass a previously indexed `snapshot_id` to review those sources. Pinned queries skip automatic refresh and use only that snapshot, even when the working tree changes. Coverage can improve for the same source identity. If a context is pending, a pinned query reports the gap. Follow a live match using its own `snapshot_id`, `context_id` and symbol ID to keep definition and graph queries on the same sources.

## Versioned result envelope

Structured MCP content and JSON text fallback contain the same payload as the CLI. Each payload contains these fields.

- `schema_version` (1), `workspace_id`, `snapshot_id`, and `current_snapshot_id`. A missing index has a null `snapshot_id`; an unavailable current capture has a null `current_snapshot_id`.
- `completeness` (`complete`, `partial`, `unavailable`), `context_ids`, and `context_coverage` (pairs of context ID and coverage). Completeness applies to the indexed scope.
- `query_coverage` reports the operation, subject, depth, optional edge kind, status and reason codes for the five navigation tools above. The scope is the returned `context_ids`. Other operations return null.
- `coverage_details` maps each analysed context ID to independent `bindings`, `locations` and `instances` statuses. The counts `token_edges`, `application_edges` and `missing_edges` cover ordinary references, citations and DEF expansions, excluding substitution-value edges. `instance_count` counts instance sites. `instance_gaps` counts missing owners, paths or origin links. The map is empty for non-navigation responses and omits older contexts until refresh.
- `module_freshness` lists each root path, context ID, snapshot ID, status and affected inputs in `changed_inputs`. A context can be `current`, `stale`, `unindexed`, `pending` or `unavailable`. An import edit can affect multiple roots. A new library candidate can change resolution.
- `stale` summarizes the live query scope. A pinned response compares the selected snapshot with the working tree. A null value means freshness is unavailable. Each search match carries its source `snapshot_id` and `stale` flag. Stale matches include a warning with the affected path.
- `absence` is `absent` for an empty search or definition with current, complete coverage of the selected scope. It is `unknown` when freshness or coverage leaves a gap and null for other results.
- `refresh_state` reports `queued`, `running`, `pending`, `failed` or `disabled` when applicable. Inspect diagnostics for failures. With execution disabled, live queries still check freshness.
- `items`, which contain symbol records (including `id`, `qualified_name`, declaration span and context) for search, definition and ambiguous graph selections. Graph items contain `edge`, `source`, `target` and `distance`. Status and refresh items describe published contexts with their root-module paths, or discovered contexts before the first index.
- `diagnostics`, `next_cursor`, `page_truncated` and `depth_truncated`. Page and traversal limits are independent of semantic coverage.

### Reading query coverage

- `complete` means the selected operation has scan evidence for its scope, with no relevant gaps or page or depth limits. An empty result supports absence within that indexed scope. Check the requested relationship and context before drawing a wider conclusion.
- `partial` means the answer has a known limitation. For example, `skipped_instance_body` can affect reverse searches even when the missing consumer is absent from the result. A forward search considers the owners it expanded. A dropped edge with a known target affects reverse searches for that target. Unlocalized gaps apply to the entire selected scope.
- `unknown` means the query could not establish coverage. Examples include ambiguous selectors, unavailable scan evidence, pending contexts and failed freshness checks. Older databases and the XML reader lack the scan markers. Refresh with the version 3 helper to collect them.

Check each result's `provenance` and `span_kind` for the reliability and precision of that match. A reference can have a resolved target and an application range that is sufficient to read the expression. An unrelated range does not affect a direct citation search. A conservative dependency can still be useful even when the search is partial. A continuation page reports `previous_page` because it contains only part of the answer.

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

Read `items[0].job_id` from the submission response. The job record contains the request, state and result. The result is null while queued or running. A completed TLC job can report `passed` or `property_violated`. Check `result.outcome` for the verdict and `result.evidence` for the process exit code and trace length. Cancelling a terminal job returns its existing result.

`cancel_job` and `cancel-job` wait up to five seconds for cancellation and cleanup. If the stop request was recorded but cleanup is still pending, the response contains the job ID, `state: running`, a null result, partial completeness and a `cancellation_pending` diagnostic. Poll `get_job_status` or `get-job-status` with the same ID. A pending response can have unavailable workspace freshness. If the server cannot confirm the stop transaction, it returns an error. Check status or retry cancellation.

If a database error other than lock contention prevents a status check after the stop commits, the response includes the last confirmed status and a `cancellation_status_unavailable` warning. The stop request is recorded. Check job status again for the cleanup result.

Each enabled Linux job has a monitor that survives the submitting CLI. It owns the tool process group and publishes the terminal result after process cleanup and staging removal. Cleanup or retention failures report `tool_error` even when cancellation was requested. The server recovers interrupted launches before they can block the queue. A running job with unconfirmed monitor ownership reports `recovery_required` and retains its worker reservation. This includes older running records without ownership information. Confirm process cleanup before any administrative recovery.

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

When matching obligations lack final attempt text, `obligation_attempts_unavailable` lists their IDs. The diagnostic shows up to 50 IDs and reports the total when truncated. Use `get_obligations` or `get-obligations` to inspect the full inventory. A sequent with no assumptions can still have valid attempt text.
