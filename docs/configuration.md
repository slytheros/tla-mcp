# Workspace configuration

The workspace API reads TLA+ sources without editing them or executing external tools. A trusted client supplies the approved workspace root, toolchain paths, state directory and execution limits. Project configuration can select sources and libraries within that workspace and narrow the approved limits.

## Project configuration

Place an optional `.tla-mcp.toml` at the approved workspace root.

```toml
schema_version = 1
source_roots = ["specs"]
module_search_paths = ["lib", "shared"]

[execution]
enabled = false
timeout_seconds = 120
max_workers = 1
memory_mib = 1024
```

Source roots default to `["."]` and library paths default to an empty list. Both lists contain workspace-relative directories. Missing directories, parent traversal, escaping symlinks, unsupported schema versions and unknown configuration fields raise `ValueError`. The project file may disable execution or reduce the client's approved limits. It cannot enable execution or increase a limit beyond the client's approval.

## Trusted client configuration

The Python application API is also available directly. For CLI and MCP setup, see [R1 CLI and MCP tools](mcp-tools.md).

```python
from pathlib import Path

from tla_mcp.config import load_config
from tla_mcp.domain import ToolchainConfig
from tla_mcp.workspace import capture, discover

config = load_config(
    Path("/path/to/project"),
    toolchain=ToolchainConfig(
        java=Path("/usr/bin/java"),
        tla2tools_jar=Path("/opt/tla/tla2tools.jar"),
        sany_helper=Path("/opt/tla/sany-graph.jar"),
    ),
)
contexts = discover(config)
snapshot = capture(config, contexts)
```

The example paths must refer to files on the client's machine. The toolchain is optional for source snapshots. Configured tool files, including optional `tlapm`, must exist and use absolute paths. Tool fingerprints cover the approved files' paths and contents. The reference semantic toolchain is Java 17 and tla2tools 1.7.4 as established in R0.

A trusted client can also construct `WorkspaceConfig` directly with an explicitly approved absolute external library directory. The default state path is `.tla-mcp-state` within the workspace. The client may choose a separate absolute state directory. Discovery and capture perform no state writes.

## Discovery and capture

Discovery recursively inventories `.tla` files beneath source roots and creates one context per file, even if parsing will later fail. `root_module` is the workspace-relative path with the `.tla` suffix. A context's search paths begin with the root module's canonical containing directory, followed by the configured module search paths in the declared order. Repeated directories are removed while retaining their first position. Same-named modules under different paths have separate context IDs.

Capture expects the contexts returned by discovery for the current configuration. A changed root inventory requires rediscovery. The source manifest conservatively includes every `.tla` and `.cfg` file in the source and configured library trees, as well as the effective root module directories reached through contained symlinks. Bundled standard modules are covered by the JAR fingerprint. Git metadata and the designated state directory are excluded from discovery and capture.

`Snapshot.source_digests` contains sorted pairs of logical path and SHA-256 content digest. In-workspace paths are relative to the canonical workspace root. External library paths use `library://<index>/<relative-path>`, where the index is the zero-based position in `module_search_paths`. This namespace cannot collide with a workspace-relative path. Contained symlink entries retain their logical paths and are checked against their approved boundaries before reading.

The workspace ID incorporates the canonical root and validated configuration. The snapshot ID additionally includes context identities, the source manifest and toolchain digest. File timestamps and discovery order on disk do not influence these IDs. Content changes, additions, deletions, renames, changes to configured tools, and changes to ordered search paths affect the snapshot identity.

This inventory deliberately includes candidates whose actual import relationships have yet to be resolved. The semantic adapter and index publisher must check every resolved file against the approved inventory. If the adapter discovers an additional approved library, include that library in the configuration and recapture before publishing. Reject publication if any source hash changes during analysis. Task 3 implements that publication check.

## Semantic analysis

Enable SANY execution in the trusted client configuration and permit it in the project configuration. Starting from the trusted client example above, use the workspace adapter with a captured context.

```python
from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.domain import ExecutionLimits

config = load_config(
    config.root,
    toolchain=config.toolchain,
    execution_limits=ExecutionLimits(enabled=True),
)
contexts = discover(config)
snapshot = capture(config, contexts)
adapter = SanyAdapter(config)
batch = adapter.analyse(contexts[0], snapshot)
```

For standalone analysis, the adapter checks the snapshot and context. During an index refresh it uses the capture validated by the index, which is rechecked before publication. The adapter stages captured module candidates in search order in a private directory beneath the approved state directory, and runs the configured Java frontend. It verifies staged source hashes, uses the configured JVM heap and process timeout budgets, and removes the private files when analysis ends. A JVM heap cap limits each Java heap. Process-wide memory enforcement belongs to the verification runner. No authored source files are changed.

`AnalysisBatch` contains symbols, typed edges, module instances, proof outlines, diagnostics, input digests and completeness. Symbol and instance IDs incorporate the snapshot and resolution context. Qualified names can repeat, especially for lexical declarations, so use IDs when following edges. Source paths are workspace-relative, use the configured `library://<index>/` namespace for external libraries, or use `jar://<name>.tla` for bundled modules. The JAR fingerprint covers bundled inputs.

The adapter preserves SANY's explicit bindings, including bound parameters, local definitions, instantiated operators and substituted values. It verifies module headers, EXTENDS targets, identifiers and ordered DEF entries against the staged source. Repeated names have separate occurrences. The edge's `span_kind` records the precision. Source positions use one-based lines and columns with exclusive ends and SANY's eight-column tab stops.

The Java helper supplies operator positions from the syntax tree. The adapter checks spelling and bounds before returning a token span. For these refined operators, `application_span` retains the enclosing expression when it differs from the token. A parameterized instance such as `SF(object)!SemTakeAt(call,entry)` can point to the member token `SemTakeAt`. For a parameterized proof selector, the helper checks SANY's explicit enclosing theorem or step against the label in the selector. Unverified positions retain an application span or an unavailable location.

An instance substitution retains its bound formal and value references, expression text and default-substitution indicator when available. Generated default references are labeled with the instance location. Instance expansion symbols retain the INSTANCE declaration span supplied by SANY. When the helper supplies a verified source declaration, `origin_id` points to that declaration in the same context. Each instance keeps its own symbol and substitution identities. Missing origins and ambiguous nested and LET instance contexts remain partial.

For a verified nested instance, the symbol's `instance_path` lists the instance IDs from outermost to innermost. The adapter checks each substitution wrapper against its declaration and the enclosing module's EXTENDS chain. In a forward dependency query, `instance_projection` identifies a direct use recovered from the source declaration of a single-level copy. The adapter projects built-ins and simple substitutions to one bound name. The range points to the authored use. Skipped bodies still qualify the search because more dependencies may exist. Reverse searches use the stored graph and account for those gaps.

The index stores graph scan evidence separately from the context totals. An empty gap list records a completed scan with no detected graph omissions. An absent list indicates unavailable evidence. When a reference cap drops a use, the index retains the known owner, target and relationship for scope checks. A query can therefore report complete direct citations while a different owner's missing body makes reverse impact partial. See [query coverage](mcp-tools.md#reading-query-coverage).

Completeness describes the supported source graph for the selected context. Complete batches have no detected gaps in that graph. Partial batches retain available bindings and report source errors, missing locations, capped body references or unsupported scope. Unavailable batches report tool, snapshot or export failures. External visibility enumeration, implicit proof hypotheses and generated proof obligations require additional analysis beyond Task 2.

## Direct SANY graph helper

With `sany_helper` or the CLI option `--sany-helper /absolute/path/to/sany-graph.jar`, the adapter invokes SANY once and reads a versioned stream of graph records from the private staging directory. The reader supports `sany-graph-1` through `sany-graph-4`. Version 2 adds operator positions and source declaration links. Version 3 records completed body scans and nested substitution sites for query coverage. Version 4 sends theorem definitions, assumption uses and module exports as structural facts with their source spans. Without a helper the adapter uses the XML exporter. The helper is an approved executable input. Its path and digest participate in snapshot identity. A failed helper run reports diagnostics under the configured timeout and heap limits.

Build the helper from the repository root using a JDK 17 or newer and the pinned tla2tools 1.7.4 JAR. This version exposes INSTANCE substitutions through a package-private field, so the helper uses the `tla2sany.semantic` package. Use a new classes directory for each build.

```sh
classes=$(mktemp -d)
javac --release 17 -cp /opt/tla/tla2tools.jar -d "$classes" tools/SanyGraph.java
jar --create --file /opt/tla/sany-graph.jar --date=2026-01-01T00:00:00Z -C "$classes" .
```

The helper visits authored bodies by SANY node identity. It records instantiated declarations and substitutions separately and skips repeated traversal of generated copies of a definition's body. Consequently, the dependency list of an instantiated operator can omit references from its expanded body. The graph retains the binding at the call site and the references in the original definition. Both readers use the same source mapping, proof outline construction and reference cap. Set `TLA_MCP_SANY_HELPER` to the built JAR when running integration tests to exercise both paths.

## Persistent semantic index

Compose the application with the approved workspace configuration and the SANY
and SQLite adapters.

```python
from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.index import SemanticIndex

store = SQLiteStore(config)
index = SemanticIndex(SanyAdapter(config), store)
snapshot = index.refresh(config)
published, batches = store.read_generation(snapshot.workspace_id, snapshot.id)
```

Each approved configuration has its own `index-v2-<workspace-id>.sqlite3` database
under the designated state directory. SQLite uses WAL, foreign keys and a schema
version check. The database retains previous snapshots. Pass an explicit
snapshot ID to retrieve historical data or omit it to retrieve the published head.
The filename retains the v2 prefix. Opening a version 2 database upgrades its
schema to version 3 in place and preserves existing snapshots. Version 2 readers
reject the upgraded schema because they cannot read shared occurrences.

The index reuses a context's semantic batch when its resolved input hashes,
context identity, toolchain identity and module candidate paths match. Changes
to imported files, added or deleted candidates that could change resolution,
and changed library order trigger analysis as needed. When reusing a batch
across snapshots, all graph, instance and proof identities are regenerated
using the new snapshot ID. Keep the analyzer's extraction settings fixed for a
workspace configuration.

Uncached contexts are analysed concurrently up to the approved `max_workers`
limit. Each worker has its own staging directory and SANY timeout and heap
budget. Workers stage completed batches in a private SQLite database. The index
publishes all validated batches atomically after every context has finished.
The benchmark can use spawned analysis processes with `--processes`. For
programmatic use, pass `processes=True` to `SemanticIndex` with the SANY
adapter and SQLite store. Spawned workers require an importable entry point.

The store compresses input digests and proof outlines per context. Edges use
integer symbol keys, numeric source coordinates and a per-context dictionary
for paths, kinds, provenance and other labels. The public IDs and edge order
are preserved when reading a graph. Statements and comments share a text table
across snapshots. FTS5 indexes the symbol view using those shared values.
Imported operator references can share one set of occurrences across contexts and snapshots. The index checks resolved imports, declarations, bindings and the ordered occurrences before sharing. The pilot uses fully scanned operators with at least eight reference sites and skips ambiguous or instantiated endpoints. Each context retains its own symbol mappings, ordinals and coverage evidence. Readers merge both forms in the original order. Opening an existing version 2 database adds the sharing tables and keeps historical edge rows readable.

An unchanged refresh checks the cached input closures without loading the graph.
A changed refresh loads each reused context separately to regenerate its IDs.

The store publishes context graphs, source manifests, diagnostics and coverage
together in a transaction. It recaptures the inputs immediately before advancing
the head. An interrupted transaction or a changed source inventory leaves the
previous snapshot available. Coverage can be complete, partial or unavailable.
Retries of the same input snapshot can improve coverage. An analysis version change
also permits replacement at equal coverage and invalidates existing cursors. Existing
databases can be read before refresh. Older batches may lack coverage details or query scan evidence.
Changing only the Python mapping version leaves the input snapshot and verification
evidence identity intact. Use `read_generation` when
consuming snapshot metadata and its batches together, so both come from the same
read transaction.

The semantic index includes forward and reverse edge indexes, symbol lookups
and FTS5 over symbol names, statements and comments. Module comments are indexed
with their module, and comments within declaration spans are indexed with their
symbols. Proof outlines and module substitutions also round trip with the
analysis batches. Verification jobs and their evidence use a separate private
database under the workspace state directory.

## Semantic navigation

Use `SemanticQueries` with the same store as the semantic index.

```python
from tla_mcp.queries import SemanticQueries

queries = SemanticQueries(store)
context_id = batches[0].context_id
matches = queries.definition(snapshot.id, "SomeModule!SomeTheorem", context_id)
# Select the desired candidate by its opaque ID if the lookup is ambiguous.
if len(matches.items) == 1 and not matches.next_cursor:
    dependencies = queries.traverse(snapshot.id, matches.items[0].id, "forward", depth=2)
    affected = queries.impact(snapshot.id, matches.items[0].id, depth=2)
```

`search` matches names, qualified names, statements and indexed comments.
Exact names rank before prefix and other matches, with a stable ordering by
qualified name, context and symbol ID. Search and definition accept an optional
context ID. Without one, their results report the coverage of each indexed
context. Definitions return all matching candidates with an ambiguity diagnostic
when necessary. Callers select a candidate by ID before exploring its graph.

`traverse` follows forward or reverse edges within the selected symbol's
resolution context. `impact` follows reverse edges in the same context. Each
result includes the source and target symbols, edge kind, provenance, occurrence
span and its precision, and traversal distance. Citation and DEF expansion
edges remain distinct. Module and proof containment are indexed structural facts.
When used as dependencies, their implication is conservative. Other uncertain
edges retain their recorded provenance. SANY does not establish implicit proof
hypotheses, which remain a later proof-context capability.

Every page includes the snapshot ID, schema version, selected context IDs,
coverage for each selected context, aggregated completeness and diagnostics.
Depth and page limits are independent of frontend coverage. The depth defaults
to 2 and permits values from 1 to 8. The page size defaults to 50 and permits
values from 1 to 200. Pass `next_cursor` with the same query parameters to get
another page. A cursor cannot be used across snapshots or after a coverage
upgrade to the same input snapshot.

The optional pinned SlytherOS navigation test uses the interaction suite and
trusted TLAPS library from the R0 trial. Set `TLA_MCP_INTERACTION` to the suite
directory and `TLA_MCP_TLAPS` to the pinned `TLAPS.tla` file. Use
`TLA_MCP_REQUIRE_INTERACTION=1` to require these inputs during the test run.

## Verification evidence

Use the snapshot ID returned by submission and the workspace-relative module path.
Use the same workspace, state directory, toolchain and execution settings as the
original job. An index refresh is optional.

```sh
tla-mcp --workspace /path/to/project --enable-execution --java /usr/bin/java \
  --tla2tools-jar /opt/tla/tla2tools.jar get-evidence Counter.tla --snapshot-id "$snapshot"
```

MCP exposes `get_evidence(snapshot_id, target, limit=50, cursor=None)`. The page
lists terminal jobs in submission order. Use the same arguments with `next_cursor`
to continue. If another job finishes for this snapshot and target, restart at the
first page. The limit ranges from 1 to 200.

Each item includes the selection, outcome, completion metadata, diagnostics and
artifact digests. SANY produces `semantic-check` evidence, TLC produces
`finite-check` evidence and TLAPM produces `deductive-proof` evidence. For TLAPM,
`complete` describes the report. Check `outcome` for the proof verdict and
`summary` for missing or omitted steps. The `cache` field reports `cached` if
any attempt used a cache, `fresh` if every attempt reported a fresh check and
`unknown` otherwise. Individual attempts remain available through `get_obligations`.

The `freshness` field compares recorded inputs with the current workspace.

- `current` means the snapshot, source and library inventory, selected configuration,
  toolchain, runner, project manifest and retained artifacts match.
- `stale` means a recorded input changed. The inventory includes all resolution
  candidates, so an unrelated module edit can also invalidate a result.
- `unknown` means provenance is missing or the evidence cannot be checked. Jobs
  created before evidence recording remain readable with this classification.

The private `jobs-<workspace_id>/artifacts` directory stores logs, traces and
obligation reports by SHA-256 digest. The API returns the digest map. Missing or
changed copies produce a partial page with a diagnostic.

### Project declarations

An optional `.tla-mcp-project.json` at the workspace root declares requirements,
cases and links. For example, a project can associate one requirement with both
a finite model check and a proof.

```json
{
  "schema_version": 1,
  "policy": "project-review-v1",
  "requirements": ["R1"],
  "cases": [
    {"id": "model", "tool": "tlc", "target": "Counter.tla", "configuration": "Pass.cfg"},
    {"id": "proof", "tool": "tlapm", "target": "CounterProof.tla", "proof": "CounterProof!Safety"}
  ],
  "links": [
    {"requirement": "R1", "case": "model"},
    {"requirement": "R1", "case": "proof"}
  ]
}
```

Use unique IDs and workspace-relative paths. Match the tool, target, TLC
configuration and optional TLAPM proof selector exactly. Omit `proof` for a
whole-module check. The server records matching links at submission with
`project_declared` provenance. The optional policy name is descriptive.
Generic jobs always return `project_approved: false`. Invalid manifests produce
partial evidence with a diagnostic. The manifest limit is 1 MiB, with up to
200 matching links and 32 KiB of encoded link identifiers per selection.

### SlytherOS reports

The external benchmark adapter reads the pinned checkout's inventories,
verification contract and declared links. Use `read_report(directory)` to
inspect a schema 2 report and verify its listed artifact digests. To check
acceptance, supply the approved SlytherOS Python 3.15 interpreter explicitly.

```python
from pathlib import Path
from benchmarks.slytheros.adapter import load_project, verify_report

project = load_project(Path("/path/to/pinned/SlytherOS"))
report = verify_report(project, Path("/path/to/retained/report"),
                       python=Path("/path/to/approved/python3.15"))
```

The adapter checks the runner and policy digests and invokes the project's
`verify-evidence` command. `passed` preserves the recorded verdict, including
expected failures in negative controls. `complete` covers the selected inventory,
including prerequisites. `runner_exit` and `runner_message` preserve the
acceptance check. A scoped report can pass all its controls while remaining
ineligible for approval. Approval applies to the verified report only. The
project's `verify-combined` command governs a full suite collection.
