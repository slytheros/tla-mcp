# Standalone TLA+ MCP server implementation plan

Date: 21 December 2026
Status: proposed for implementation
Working repository and package names: tla-mcp and tla_mcp

> For agentic workers: use the superpowers subagent-driven-development or executing-plans workflow when implementation begins. Complete each task's test cycle, record actual results and review the change before committing it. All commands in this document describe future implementation and verification.

**Goal.** Deliver a standalone, local-first TLA+ development server that provides reliable semantic navigation, proof discovery, model checking and proof management to agents and CLI users, with SlytherOS as the primary benchmark.

**Architecture.** A Python application owns workspace, snapshot, graph, query, verification and evidence policies. SANY, SQLite, TLC, TLAPM, MCP, the CLI and optional project integrations implement interfaces at its boundaries. The initial release delivers semantic navigation and proof dependencies independently of the verification runners.

**Tech stack.** Python 3.12+, uv with a locked environment, the official MCP Python SDK (compatible released 2.x series selected and locked at bootstrap), pytest, Ruff, SQLite with FTS5, and the project's configured Java and TLA+ tools. Use Java 17 and the pinned tla2tools.jar 1.7.4 for the initial SlytherOS benchmark. Native TLAPM installation is optional until proof runs are enabled. All of these are proposed technical selections.

**Spec.** The requirements in this document consolidate the agreed standalone server design. Record the architecture and requirements sections in docs/design.md at repository bootstrap. Store this plan in docs/plans/2026-12-21-implementation.md.

## 1. Scope and release sequence

| Release | Scope | Decision gate |
| --- | --- | --- |
| R0 | SANY extraction feasibility and representative fixture corpus | Resolve symbol identities, instantiations, source spans and proof reference coverage |
| R1 | Workspace, semantic index, dependency queries, MCP and CLI | Demonstrate reliable navigation on the SlytherOS interaction suite |
| R2 | Proof context, structural lemma discovery and benchmark harness | Run full product-suite indexing and paired agent navigation benchmark |
| R3 | TLC, TLAPM, asynchronous jobs and evidence | Correctly classify positive, negative and incomplete runs |
| R4 | Project integrations, full benchmark and portable packaging | Demonstrate representative independent projects and SlytherOS policy conformance |

The standalone repository owns generic TLA+ behavior. SlytherOS supplies an external, revision-pinned benchmark checkout through an explicit path. Project integrations live at the boundary. The generic package must install and work on a small TLA+ specification with no SlytherOS installation.

## 2. Repository layout

```text
tla-mcp/
├── README.md
├── LICENSE
├── CONTRIBUTING.md
├── pyproject.toml
├── uv.lock
├── .gitignore
├── .github/workflows/ci.yml
├── docs/
│   ├── design.md
│   ├── configuration.md
│   ├── mcp-tools.md
│   ├── benchmark.md
│   ├── compatibility.md
│   ├── decisions/
│   │   └── 0001-semantic-frontend.md
│   └── plans/2026-12-21-implementation.md
├── src/tla_mcp/
│   ├── __init__.py
│   ├── domain.py
│   ├── workspace.py
│   ├── index.py
│   ├── queries.py
│   ├── proof_context.py
│   ├── verification.py
│   ├── evidence.py
│   ├── config.py
│   ├── adapters/
│   │   ├── __init__.py
│   │   ├── sany.py
│   │   ├── sqlite_store.py
│   │   ├── process.py
│   │   ├── tlc.py
│   │   ├── tlapm.py
│   │   ├── artifacts.py
│   │   └── project_manifest.py
│   ├── cli.py
│   ├── mcp_server.py
│   └── main.py
├── tests/
│   ├── unit/
│   ├── integration/
│   ├── contract/
│   └── fixtures/
│       ├── semantics/
│       ├── verification/
│       └── protocols/
├── benchmarks/
│   ├── README.md
│   ├── runner.py
│   ├── score.py
│   ├── tasks/
│   │   ├── pilot.json
│   │   ├── navigation.json
│   │   └── verification.json
│   └── slytheros/
│       ├── corpus.json
│       ├── oracle.json
│       ├── adapter.py
│       └── README.md
└── examples/
    ├── calculator/
    └── protocol/
```

Files are introduced in their owning task. An optional java/ directory is introduced only if R0 establishes the need for a SANY helper. Generated databases, artifacts, benchmark results and external source checkouts are ignored. The project-neutral manifest adapter belongs to the package. The SlytherOS-specific adapter belongs to the benchmark, and may be distributed separately after its interface stabilises.

### Component responsibilities

| File | Responsibility |
| --- | --- |
| domain.py | Immutable application types, semantic identity, provenance and verification outcomes |
| workspace.py | Approved paths, resolution contexts, source discovery and content snapshots |
| index.py | Index construction, completeness, invalidation and publication |
| queries.py | Symbol lookup, bounded graph traversal and impact analysis |
| proof_context.py | Proof step context, obligation linkage and candidate lemma ranking |
| verification.py | Job lifecycle, policy-neutral orchestration, cancellation and result classification |
| evidence.py | Evidence identity, freshness and generic requirements links |
| config.py, main.py | Validated configuration and composition of concrete adapters |
| adapters/ | External process, data storage and tool-specific representation conversion |
| cli.py, mcp_server.py | Input validation, command/tool schemas and result presentation |

Runtime data can pass through application-owned interfaces to adapters. The domain and application modules import neither the MCP SDK nor concrete SQLite, SANY, TLC or TLAPM adapters. CLI and MCP call the same application operations. Tools are local, with a stdio server as the supported MCP transport in R1.

## 3. Contracts and global requirements

### Semantic representation

All IDs are opaque strings within the exported API. A workspace identifies the canonical approved root and configured analysis context. A snapshot identifies the source, resolved module/library inputs and semantic tool identity. A module instance records its source module, parent scope, instance path and substitutions. A symbol identifies its declaration and, where applicable, instance context within a snapshot. A reference includes its actual source span and target identity or an explicit unresolved diagnostic.

The shared Python types in domain.py are initially:

- WorkspaceConfig(root, source_roots, module_search_paths, toolchain, state_dir, execution_limits)
- ResolutionContext(id, root_module, ordered_library_paths)
- SourceSpan(path, start_line, start_column, end_line, end_column)
- Snapshot(id, workspace_id, source_digests, toolchain_digest, config_digest)
- Symbol(id, kind, name, qualified_name, context_id, span, statement)
- Edge(source_id, target_id, kind, provenance, span, detail)
- Diagnostic(code, severity, message, span)
- AnalysisBatch(context_id, symbols, edges, diagnostics, input_digests, completeness)
- QueryPage(snapshot_id, items, diagnostics, completeness, next_cursor)
- VerificationRequest(snapshot_id, tool, target, configuration, timeout_seconds, memory_mib, workers)
- VerificationResult(job_id, snapshot_id, outcome, tool_identity, configuration_digest, evidence, diagnostics)

Use 1-based line and column coordinates with end positions exclusive. Paths are relative to the workspace or a configured library identity. Canonicalise paths and validate containment before use. A symbol identifier is deterministic for the same snapshot and semantic context. Edits or renames may create new identities. Resolve aliases by actual binding, not by textual equality.

Node kinds: module, module_instance, operator, constant, variable, parameter, assumption, theorem, proof_step, obligation, configuration, requirement, verification_result. Edge kinds include contains, extends_module, instantiates_module, substitutes, references, cites, expands, visible_hypothesis, generates_obligation, checks, records_result, and covers_requirement. Every edge carries provenance: resolved, conservative, heuristic, or project_declared. In particular, a visible hypothesis is distinct from an explicit citation, and an actual TLAPM obligation is distinct from source-derived proof context.

Snapshots have complete, partial or unavailable analysis status. Coverage is explicit for each context. Unknown or stale data must surface as diagnostics or a separate older snapshot. The server must never silently treat incomplete or unresolved input as a complete impact analysis. Graph queries return only the selected snapshot and context or explicitly aggregate named contexts.

### Persistent index

Use one SQLite database per approved workspace and configuration in its designated state directory. Initial schema tables: schema_version, snapshots, contexts, files, symbols, edges, diagnostics, index_head, jobs, evidence. Primary keys and foreign keys include snapshot/context identity where necessary. Index symbol names, edge source and target, and file/module identity. FTS5 indexes symbol names, statements and comments for retrieval. Use WAL and explicit transactions. Stage a new index generation and atomically advance the published head only after validating every source hash used by that generation. Failed or interrupted publication leaves the previous complete generation queryable. Partial generations may be published with explicit coverage and diagnostics. Reuse unchanged semantic batches where their full import and resolution closure is unchanged.

### Verification and project policy

Run external tool processes with argument arrays, explicit authorised executable and library identities, controlled environment, private working directories and enforced time/resource budgets. Execution is local and disabled until trusted toolchain configuration enables it. Use approved project runners when provided. Prevent arbitrary command submission or executable resolution through model-generated arguments. Use sandbox/container isolation for strong filesystem, network or memory limits when required by the project. Do not advertise limits a runner cannot enforce.

Verification outcome values: passed, property_violated, proof_failed, incomplete, invalid_input, tool_error, timed_out, cancelled, unavailable. Each result records selection, completion and diagnostic metadata. Passing proof results require positive evidence that the selected obligations completed successfully. Empty selections, omitted or missing proofs, unrecognised output and truncated protocol streams must produce explicit non-passing outcomes. Preserve individual backend attempts and distinguish cached, fresh and unknown evidence. The configured project's acceptance policy may impose additional constraints and remains authoritative.

The initial index is read-only with respect to authored source. The server may write only its approved index and artifact directories. Benchmark mutations use disposable checkouts. Credentials, source contents and verification artifacts stay local by default. The generic server does not certify implementation correspondence.

### MCP and CLI contracts

R1 tools: workspace_status, refresh_index, search_symbols, get_definition, get_references, get_dependencies, analyse_impact. R2 adds find_lemmas and get_proof_context. R3 adds submit_verification, get_job_status, cancel_job, get_obligations, get_counterexample and get_evidence.

Queries accept a symbol ID or qualified name plus optional context. Ambiguous names return candidates, with no arbitrary target selection. Query results include schema_version=1, snapshot_id, completeness, items, diagnostics and next_cursor. Default page size 50, maximum 200, default traversal depth 2, maximum 8. Cursor binds the snapshot, query parameters and ordering. A traversal reaching a page or depth bound reports that fact. Verification responses identify the job and selected snapshot, and expose compact diagnostics or bounded artifacts. JSON CLI commands provide the same data contract.

Example CLI:
```sh
tla-mcp --workspace /path/to/project index
tla-mcp --workspace /path/to/project search PreserveChronology
tla-mcp --workspace /path/to/project dependencies 'ReceiveChronologyProof!PreserveChronology' --depth 2
tla-mcp --workspace /path/to/project impact 'ReceiveChronologyProof!PreserveChronology'
tla-mcp --workspace /path/to/project serve
```

Example project configuration (proposed .tla-mcp.toml):
```toml
schema_version = 1
source_roots = ["specs"]
module_search_paths = ["lib"]

[toolchain]
java = "/usr/bin/java"
tla2tools_jar = "/opt/tla/tla2tools.jar"
tlapm = "/opt/tlaps/bin/tlapm"

[execution]
enabled = false
timeout_seconds = 120
max_workers = 1
memory_mib = 1024
```

The paths are illustrative. Workspace paths are supplied by an approved client configuration. Tool paths and execution capability must be trusted configuration, with project files treated as inputs. Project configurations may narrow runtime and cost constraints.

## 4. Implementation tasks

Each task has a red-green-test cycle. Run the named tests before implementation and observe the expected failure, implement the specified interface, run the named tests and relevant preceding tests, review the diff, then commit only that task's files. For tool-integration tests, require a configured toolchain and record its identity. A missing binary produces a reported skip on developer systems and a failing prerequisite in the designated integration CI job.

### Task 0. Bootstrap the independent repository and semantic feasibility trial (R0)

Files: pyproject.toml, uv.lock, README.md, CONTRIBUTING.md, .gitignore, docs/design.md, docs/decisions/0001-semantic-frontend.md, docs/plans/2026-12-21-implementation.md, tests/fixtures/semantics/, tests/integration/test_sany_feasibility.py, CI workflow.

- [x] Initialise a separate repository using the approved license and repository name. Pin the selected Python dependencies and document the Java 17 / TLC 1.7.4 baseline. Set up pytest, Ruff, package entry point and CI for unit/integration tests.
- [x] Define authored small fixtures: distinct same-named operators in modules A and B, named instances using different substitutions, LOCAL visibility, nested LET, bound name shadowing, proof labels and BY ONLY/DEF references, a recursive operator, an invalid module, and a config with constant substitutions and properties.
- [x] Write test_export_preserves_bindings_and_locations asserting fixture references resolve to the expected declaration identity and source span. Write test_proof_export_coverage asserting that every required proof edge is either supported or classified explicitly as unavailable.
- [x] Run a bounded 90-minute frontend trial using SANY's XML exporter and the 1.7.4 jar. Inspect the XML representation against hand-reviewed expectations and an interaction-suite theorem. Record the observed coverage, missing/ambiguous fields, time and memory. Do not change the TLA+ toolchain silently.
- [x] Select the frontend based on the trial: consume XML if required bindings and proof structure are available. Otherwise build a small Java SANY semantic-tree exporter behind the same adapter boundary. If neither route can establish a required binding, document the limitation and defer that scope pending a design decision.
- [x] Run uv run --locked pytest tests/integration/test_sany_feasibility.py -v with the selected toolchain. Gate: every supported fixture passes and limitations are explicit. Commit the bootstrap and frontend decision.

Completed 23 December 2026. See `docs/r0-trial-final-report.md` and `docs/decisions/0001-semantic-frontend.md` for measured results, the accepted scope and deferred limitations.

This trial is the highest-priority technical risk. It prevents building a query engine around an assumed SANY export contract.

### Task 1. Workspace and source snapshots (R1)

Files: domain.py, config.py, workspace.py, tests/unit/test_workspace.py, docs/configuration.md.

Interface: discover(config: WorkspaceConfig) -> tuple[ResolutionContext, ...]; capture(config: WorkspaceConfig, contexts: tuple[ResolutionContext, ...]) -> Snapshot.

- [x] Tests: same contents and same context produce identical snapshot IDs; edit changes ID; ordered library paths change ID; same-named modules under different roots stay distinct; invalid or escaped symlink paths are rejected; deletion or rename changes the source manifest.
- [x] Implement typed configuration, path validation, source discovery, separate resolution contexts and deterministic SHA-256 identities. Capture source and library closure inventories; if the adapter discovers additional libraries, include them before publication.
- [x] Run uv run --locked pytest tests/unit/test_workspace.py -v. Gate: deterministic identity and path containment.

Completed 23 December 2026. The locked workspace suite passed 26 tests after the initial red run and independent review. The full locked suite passed 119 tests with one existing scratch-fixture skip after allowing TLC to open its local RMI socket. The supplemental full-suite run used the host Java 25.0.5.1 and the unchanged pinned tla2tools 1.7.4 JAR (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`). The Java 17 reference toolchain from R0 remains the baseline. See `docs/configuration.md` for discovery, inventory, path approval and the Task 3 publication check.

### Task 2. Semantic extraction adapter (R1)

Files: adapters/sany.py, domain.py, tests/integration/test_sany.py, tests/fixtures/semantics/.

Interface: analyse(context: ResolutionContext, snapshot: Snapshot) -> AnalysisBatch. The adapter implements this operation using the frontend selected in Task 0.

- [x] Tests: fixture operator references follow the correct declaration after scope shadowing; instantiated names respect explicit and default substitutions; identical declarations under different instance contexts have different IDs; local definitions stay within their scope; errors produce partial analysis and diagnostics; invalid or unsupported frontend output produces explicit unavailable coverage.
- [x] Implement SANY invocation, safe XML decoding or Java helper decoding, source-span mapping, module/instance/symbol identities and reference/edge production. Use the language tool's actual binding information. Keep unrecognised data at the adapter boundary.
- [x] Run uv run --locked pytest tests/integration/test_sany.py -v. Gate: all reference oracle cases pass on the supported input scope.

Completed 23 December 2026. `SanyAdapter(config).analyse(context, snapshot)` uses the selected streaming XML frontend with verified snapshot staging, context-scoped IDs, explicit binding and proof edges, mapped source locations and classified completeness. The Task 2 oracle suite passed all 16 tests after red runs and independent review. The full locked suite passed 135 tests with one existing scratch-fixture skip. Ruff passed. Verification used Java 25.0.5.1 and the pinned tla2tools 1.7.4 JAR (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`). The Java 17 reference baseline was unavailable on this host. Source mapping, default substitutions and remaining XML coverage limitations are documented in `docs/configuration.md`. Task 3 still owns publication and incremental invalidation.

### Task 3. Persistent and incremental semantic index (R1)

Files: index.py, adapters/sqlite_store.py, tests/unit/test_index.py, tests/integration/test_sqlite_store.py. Shared domain serialization, SANY identity/comment extraction and workspace identity helpers support the index.

Interfaces: SemanticIndex(analyzer, store).refresh(workspace: WorkspaceConfig) -> Snapshot; SQLiteStore(workspace).open_snapshot(workspace_id: str, snapshot_id: str | None = None) -> Snapshot; replace_snapshot(snapshot: Snapshot, batches: tuple[AnalysisBatch, ...]) -> None. The store also provides read_generation for a consistent metadata and batch read.

- [x] Tests: cold build creates one node per semantic identity; unchanged refresh reuses batches; imported module change invalidates reverse closure; deletion removes affected relationships; library reorder invalidates resolution; concurrent reads see only a consistent generation; a source change during indexing rejects publication; simulated database/process interruption preserves the previous head; partial parser result stays explicitly partial.
- [x] Implement schema initialization/version checking, transactional generation publishing, batch storage and invalidation using source hashes plus resolved import closure. Handle context changes conservatively by reindexing affected roots. Add reverse-edge and FTS indexes.
- [x] Run uv run --locked pytest tests/unit/test_index.py tests/integration/test_sqlite_store.py -v. Gate: no mixed-generation results or obsolete published edges.

Execution approach:

- Allocate a database per approved workspace/configuration. Store manifests and resolved context inputs alongside the indexed graph, proof outlines, module instances and coverage.
- Compare captured tool identity, context identity, resolved input hashes and candidate path sets before reusing a batch. Reassign every snapshot-scoped reference and symbol ID when carrying a batch forward.
- Stage rows and validate the current source and tool inventory within the write transaction before advancing the head. Retain previous input snapshots. Retry improved same-snapshot coverage atomically and preserve existing batches of equal or better coverage.
- Verify reuse against fresh SANY extraction, including proof and substitution identities. Verify rollback with both an exception and an abruptly terminated writer, and test concurrent reads of the published generation.

Completed 23 December 2026. The Task 3 suite passed all 17 tests with the locked Python environment, including real SANY graph reuse, imported module changes, deletion, FTS retrieval, source-change rejection, concurrent reads and exception/process interruption rollback. The full locked regression suite passed 152 tests with one existing scratch-fixture skip. Ruff passed. Independent review findings on same-snapshot coverage, source validation and root input membership were addressed. Verification used Java 25.0.5.1 and the pinned tla2tools 1.7.4 JAR (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`). The Java 17 reference baseline remains unchanged. See `docs/configuration.md` for composition and publication semantics. Verification job and evidence tables remain owned by the verification tasks.

### Task 4. Semantic navigation, proof references and impact analysis (R1)

Files: queries.py, domain.py, adapters/sqlite_store.py, tests/unit/test_queries.py, tests/integration/test_navigation.py, docs/configuration.md. Reuse the existing semantic fixtures.

Interfaces: search(snapshot_id: str, text: str, limit: int = 50, cursor: str | None = None) -> QueryPage; definition(snapshot_id: str, selector: str, context_id: str | None = None) -> QueryPage; traverse(snapshot_id: str, symbol_id: str, direction: str, depth: int = 2, limit: int = 50, cursor: str | None = None) -> QueryPage; impact(snapshot_id: str, symbol_id: str, depth: int = 2, limit: int = 50, cursor: str | None = None) -> QueryPage.

- [x] Tests: ambiguous same-name references return both qualified candidates; an explicit theorem citation and DEF expansion retain distinct edge kinds; cyclic graph traversal terminates; source location is correct; impact finds reverse dependencies; conservative dependencies carry provenance; partial coverage cannot claim complete impact; cursors cannot cross snapshots; bounds report truncation.
- [x] Implement indexed symbol lookup, deterministic ranking, exact source return and bounded BFS/DFS traversal. Use explicit reference graph edges for resolved dependencies and conservative visible/imported context edges where the language tool supports them. Report uncertain edges and limits independently.
- [x] Add a SlytherOS integration smoke case that resolves ReceiveChronologyProof!PreserveChronology, finds CancelChronology and links the theorem to ReceiveSafety!InvariantPreservation. Select the interaction context with its required library paths.
- [x] Run uv run --locked pytest tests/unit/test_queries.py tests/integration/test_navigation.py -v. Gate: all validated explicit reference edges match the oracle.

Execution approach:

- Compose `SemanticQueries(store)` with the persistent index. Resolve opaque IDs and exact qualified names before matching short names. Search name prefixes and indexed statement/comment text, with stable ordering. Read graph data and per-context coverage in one SQLite transaction.
- Traverse forward or reverse edges using bounded breadth-first search. Return source and target symbols, occurrence spans, depth and provenance. Treat dependency implications of structural containment conservatively. Explicit citations and DEF expansions keep their own edge kinds. Implicit proof hypotheses remain a Task 6 capability.
- Report the selected context scope, per-context completeness, page and depth limits separately. Bind cursors to the snapshot, published coverage vector and query parameters, including ordering and bounds. Use the context containing `ReceiveSafety` to validate the imported chronology theorem and reverse citation chain.

Completed 23 December 2026. The Task 4 suite passed all 11 tests, including the pinned SlytherOS interaction oracle covering ten qualified theorem citations with exact token spans, both DEF targets and the reverse chain through `ReceiveSafety!InvariantPreservation` to `ReceiveSafety!Safety`. The full locked regression suite passed 163 tests with one existing scratch-fixture skip and Ruff passed. Independent review identified qualified-name precedence and SQLite index selection issues. Both were addressed, with a regression test for qualified-name collisions. A local spot check of the same interaction graph reduced a depth-eight, 50-item module traversal from 19.36 seconds to 0.31 seconds. This measurement is preliminary and the formal performance benchmark remains in Task 7. Verification used Java 25.0.5.1 and the pinned tla2tools 1.7.4 JAR (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`). The reference Java 17 baseline remains unchanged. See `docs/configuration.md` for query composition, scope, cursor semantics and smoke-test input variables.

### Task 5. CLI and MCP vertical slice (R1 release)

Files: cli.py, mcp_server.py, main.py, queries.py, adapters/sqlite_store.py, pyproject.toml, tests/contract/test_tools.py, tests/integration/test_mcp_stdio.py, docs/mcp-tools.md, README.md.

Interfaces: shared application ports from Tasks 1–4. Tool names in section 3 are public contract names.

- [x] Tests: stdio initialization and tool discovery work using a supported MCP client; each query returns the versioned envelope; same query through CLI and MCP has equivalent payload; invalid bounds and inaccessible workspaces are rejected; structured data and human-readable fallback agree; ordinary logs do not corrupt stdout transport.
- [x] Implement CLI commands index, status, search, definition, references, dependencies, impact and serve; implement R1 MCP tools via the locked SDK and a shared application composition root.
- [x] Run uv run --locked pytest tests/contract/test_tools.py tests/integration/test_mcp_stdio.py -v; run uv run --locked ruff check . and the complete R1 test suite. Gate: install in a clean environment, connect via stdio and navigate both a standalone fixture and SlytherOS interaction.
- [x] Record R1 limitations, benchmark status and setup commands in README. R1 can now be used for code navigation.

Execution approach:

- Compose a single approved workspace at launch with the existing SANY adapter, SQLite store, semantic index and query service. Share the versioned JSON envelope across CLI output and MCP structured content and text fallback.
- Bind the server to trusted command-line configuration, with explicit approval for SANY execution. Inspect project configuration and current input identity for freshness. Preserve published metadata and diagnostics when current capture is unavailable, and require restart after a project configuration change.
- Resolve graph selectors and traverse the graph in one published read transaction. Return candidates on ambiguity and bind continuation cursors to the original tool, selector, context and bounds. References return direct incoming semantic edges without structural containment.
- Verify all seven tool contracts using the locked SDK's stdio client. Require the pinned SlytherOS interaction and TLAPS inputs, compare CLI and MCP output, and exercise the installed console entry point in a clean locked environment.

Completed 23 December 2026. The six Task 5 contract and stdio integration tests passed in a clean locked environment, including MCP 2.4.1 initialization, discovery of the seven R1 tools, structured/text and CLI payload equivalence, ambiguity and cursor binding, bounds validation, stderr logging, freshness diagnostics, and pinned SlytherOS interaction navigation through the installed console command. The full locked suite passed 169 tests with one existing scratch-fixture skip. Ruff passed. Independent review identified issues in historical context metadata, selector resolution across transactions, cursor binding and unavailable freshness. These were addressed with regression coverage. Verification used Python 3.15.3, Java 25.0.5.1 and the pinned tla2tools 1.7.4 JAR (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`). The Java 17 reference baseline remains unchanged. See `docs/mcp-tools.md` and `README.md` for R1 setup, contracts and limitations. The full product and paired-agent benchmark remains scheduled for R2.

### Task 6. Proof context and candidate lemma discovery (R2)

Files: proof_context.py, queries.py, adapters/sqlite_store.py, tests/unit/test_proof_context.py, tests/integration/test_lemma_discovery.py, docs/mcp-tools.md.

Interfaces: context(snapshot_id: str, target: str, context_id: str | None = None) -> QueryPage; find_lemmas(snapshot_id: str, goal: str, context_id: str | None = None, limit: int = 50) -> QueryPage.

- [x] Tests: nested proof labels resolve to correct parent steps; explicit citations, definition expansion and visible hypotheses remain distinguishable; theorem hypotheses are retained; a known relevant fixture lemma ranks above an unrelated one; alpha-renamed bound variables can match structural patterns when supported; candidate results are labelled heuristic. Source-derived context identifies actual obligation hypotheses as unavailable until a run supplies them.
- [x] Implement source-level context from semantic/proof representation, plus candidate retrieval using exact operators, FTS and simple normalized formula features. Document ranking weights and return the match reasons. Do not infer lemma applicability or proof validity merely from similarity.
- [x] Publish R2 MCP tools find_lemmas and get_proof_context, with corresponding CLI commands. Run uv run --locked pytest tests/unit/test_proof_context.py tests/integration/test_lemma_discovery.py tests/contract/test_tools.py -v.

Execution approach:

- Recover proof ownership and sibling order from persisted SANY outlines. Resolve proof targets and read their context within one snapshot transaction. Recover nested authored formulas from indexed theorem source and step spans, retaining ASSUME clauses, preceding same-module assumptions and preceding proof steps as conservative source context.
- Retrieve theorem declarations within the selected generation and resolution context using FTS text, resolved operator names, formula token overlap and simple outer bound-variable normalization. Sort by documented score and stable semantic identity. Return heuristic match reasons and preserve coverage and pagination.
- Expose both queries through the shared CLI and MCP service. Test nested labels and ambiguous selectors, historical source preservation, explicit citation and expansion distinctions, unavailable obligation context, ranking, and transport parity.

Completed 23 December 2026. The Task 6 and stdio integration tests passed all 12 cases, including the pinned SlytherOS interaction smoke test. The full locked regression environment passed 175 tests with one existing scratch-fixture skip. Ruff passed. Independent review identified qualified-operator alpha normalization and nested-comment tokenization defects, which were fixed with regression coverage. Tests ran directly in the existing locked Python 3.15.3 environment (MCP 2.4.1), because the host uv snap could not run in the sandbox. Java 25.0.5.1 and pinned tla2tools 1.7.4 (SHA-256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`) were used, with local subprocess and socket access for stdio and TLC tests. The Java 17 reference baseline remains unchanged. See `docs/mcp-tools.md` for ranking weights and scope limits. The indexed source context is conservative, and actual obligation hypotheses remain unavailable pending Task 9.

### Task 7. Reproducible navigation benchmark (R2 release)

Files: benchmarks/runner.py, score.py, tasks/pilot.json, tasks/navigation.json, slytheros/corpus.json, slytheros/oracle.json, slytheros/adapter.py, tests/integration/test_benchmark.py, docs/benchmark.md.

Interfaces: prepare_corpus(root: Path, revision: str) -> CorpusManifest; run_case(case: BenchmarkCase, condition: str, run_id: str) -> BenchmarkRecord; score(record: BenchmarkRecord, expected: OracleEntry) -> Score.

- [x] Tests: manifest rejects the wrong revision, dirty benchmark input or mismatched tool digest; output is sufficient to replay an indexing run; positive and negative graph-oracle cases are scored correctly; timeout and wrong answers are retained; paired metrics do not mix unmatched sessions.
- [x] Implement SlytherOS suite-aware context configuration, immutable corpus manifest, reference oracle, machine-readable results and deterministic task scoring. Run the interaction and composition corpus workloads and record build/query resource measurements. Expand to all six product suites.
- [x] Establish the six-task paired pilot in section 5 and run it only within an approved execution budget. Run uv run --locked pytest tests/integration/test_benchmark.py -v. Gate: semantic fixture/oracle correctness and reproducible corpus measurement, with explicit performance findings.

Execution approach

1. Validate the pinned SlytherOS commit, benchmark inputs and supplied tool digests. Derive separate workspace configurations from the suite inventories and record replay inputs and per-context coverage.
2. Freeze the navigation oracle and query workload from source. Run the existing index and query services in isolated processes, retain per-run results, and compare the measurements with the proposed targets.
3. Freeze six paired tasks, validate deterministic scoring and matched-session aggregation, and require a separately approved budget before running agent sessions.

The [benchmark guide](docs/benchmark.md) records replay inputs, coverage and host results. Five suites completed three cold builds and three warm sessions each. Two full composition attempts timed out after 2,400 seconds each. The single-root probe passed its oracle. The 12 paired agent sessions require an approved execution budget.

The 26 December 2026 review corrected negative scoring for partial graphs and missing selectors, and retained failed incremental runs in the summary. All 15 benchmark tests passed on the pinned corpus. The regression suite passed 195 tests with three scratch-file skips. Ruff passed.

- [x] Complete the full composition measurement and its warm sessions.

Completed 26 December 2026. The direct SANY Java API helper indexed all 380 composition roots in three cold runs at commit `87ec887`. All 300 timed queries passed the S04 oracle. All contexts were partial. The median build took 1,106.25 seconds and the three warm p95 values were 303.1, 310.5 and 306.0 ms. Peak RSS reached 4.06 GiB. These host results exceeded the provisional time and memory targets. Publication accounted for 772–786 seconds per run. The [benchmark guide](docs/benchmark.md) and [measurements](benchmarks/slytheros/measurements.json) retain the original timeouts, replay settings and per-run findings.

The follow-up fix in `c244ded` preserved citations from unnamed proof nodes and eliminated 3,242 unresolved references on the largest proof in a separate check. The full regression suite passed 245 tests with three scratch-file skips. Ruff passed. The paired agent pilot still requires an approved budget.

### Task 8. Job execution and TLC (R3)

Files: verification.py, adapters/process.py, adapters/tlc.py, adapters/artifacts.py, tests/unit/test_verification.py, tests/integration/test_process.py, tests/integration/test_tlc.py, tests/fixtures/verification/.

Interfaces: submit(request: VerificationRequest) -> str; status(job_id: str) -> JobState; cancel(job_id: str) -> JobState; result(job_id: str) -> VerificationResult | None. Job states: queued, running, completed, failed, timed_out, cancelled. A terminal state is immutable; repeated cancellation is idempotent.

- [x] Tests: successful finite check produces passed; invariant violation produces property_violated with an available trace; invalid configuration, crash and timeout preserve distinct outcomes; cancel kills/reaps the process tree under the supported runner; duplicate cancellation is idempotent; queued cancellation prevents launch; concurrent jobs cannot overwrite artifacts; resource cap or unsupported enforcement is reported before execution.
- [x] Implement job supervisor, bounded queue, approved toolchain selection, snapshot-specific source staging, cancellation and artifact retention. Use a private per-job directory, controlled Java invocation and applicable resource limits. Classify TLC output using supported protocol/exit status and retain complete trace data if available.
- [x] Implement SANY parse verification with the same result contract. Add submit_verification, get_job_status, cancel_job and get_counterexample to CLI/MCP.
- [x] Run uv run --locked pytest tests/unit/test_verification.py tests/integration/test_process.py tests/integration/test_tlc.py -v. Gate: use SlytherOS tooling model-positive and model-false under its configured runner, preserving their distinct outcomes.

Completed 26 December 2026. The [CLI and MCP guide](docs/mcp-tools.md#verification-jobs) covers the Linux runner, the shared SQLite job queue and the retained logs and traces. The local runner limits each JVM heap, enforces a wall time budget and reaps the tool process group. The 25 focused tests passed.

The SlytherOS runner at `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465` rejected the published image's input identity. Its local build passed the image checks and both scoped controls. The new supervisor checked the captured inputs with tla2tools 1.7.4. It reported `passed` for model-positive (exit 0) and `property_violated` for model-false (exit 12, two states, `AlwaysZero`). The project reserves full acceptance for unscoped evidence.

### Task 9. TLAPS verification and obligation evidence (R3)

Files: adapters/tlapm.py, proof_context.py, verification.py, tests/unit/test_tlapm_protocol.py, tests/integration/test_tlapm.py, tests/fixtures/protocols/.

Interface: parse_report(stream: bytes, selection: ProofSelection, tool_identity: str) -> ProofReport; obligations(job_id: str, limit: int = 50, cursor: str | None = None) -> QueryPage.

- [x] Tests: successful obligation sequence; failed obligation with zero process exit; omitted and missing proofs; empty selection; truncated or unrecognised protocol; repeated backend attempts and fallback; cached vs fresh status; successful selection with other module proofs outside the selection; source changed since selection; returned obligation hypotheses align with the actual run.
- [x] Implement bounded module/theorem/step targeting for supported tool versions, translate names into validated line selections, use the tool's structured obligation output, capability-detect strict mode and classify completion from the report. Preserve raw logs, backend attempt history and fingerprints. Keep selected-proof outcome scoped to that selection. Add actual obligation linkage to proof_context and get_obligations.
- [x] Run uv run --locked pytest tests/unit/test_tlapm_protocol.py tests/integration/test_tlapm.py -v. Gate: SlytherOS controls proof-positive, proof-false, proof-omitted, proof-missing and prove-empty-selection report the expected distinct classifications. Backend errors, interrupted runs and unsupported temporal capability remain visible.

Completed 26 December 2026. The [CLI and MCP guide](docs/mcp-tools.md#tlapm-proof-jobs) covers scoped proof jobs and obligation queries. Named selections use the indexed source range. A pass requires strict mode and a complete, nonempty Toolbox report. The runner retains raw logs, ordered attempts and available fingerprints. Proof context links the final sequent by job, snapshot, resolution context and source span.

The SlytherOS local runner at `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465` passed all seven selected controls with TLAPM v1.6.0-slytheros.2. The adapter classified the retained reports as `passed` for proof-positive and proof-support, `proof_failed` for proof-false, and `incomplete` for proof-omitted, proof-missing and prove-empty-selection, with distinct diagnostics. The fallback report retained the failed SMT attempt and the successful Zenon attempt. A separate scoped run proved a theorem with missing and omitted proofs outside its range.

The locked focused suite passed 36 tests. The full suite passed 307 tests with six skips for optional benchmark inputs and scratch exports. Ruff passed. Independent review led to regression checks for contradictory summaries, oversized fields, shared-line proof locations and partial report coverage. The full run used the pinned SANY helper and SlytherOS fixtures with local socket access for MCP and TLC.

### Task 10. Evidence freshness and project integration (R3 release)

Files: evidence.py, adapters/project_manifest.py, benchmarks/slytheros/adapter.py, tests/unit/test_evidence.py, tests/integration/test_project_integration.py, docs/configuration.md.

Interfaces: record(result: VerificationResult) -> EvidenceRecord; get_evidence(snapshot_id: str, target: str, limit: int = 50, cursor: str | None = None) -> QueryPage; evaluate_freshness(record: EvidenceRecord, snapshot: Snapshot) -> Freshness. Freshness values: current, stale, unknown. Freshness incorporates source closure, selected config, toolchain identity, runner/policy identity and recorded inputs.

- [x] Tests: evidence becomes stale after changes to imported sources, configuration or toolchain; cached evidence is marked; missing provenance is unknown; requirement links carry project_declared origin; a finite TLC check remains distinct from deductive proof evidence; unrecognised acceptance policies cannot produce project-approved results.
- [x] Implement evidence metadata, content-addressed logs/artifacts and an optional generic project manifest schema for requirements, cases and links. Expose get_evidence through CLI/MCP.
- [x] Implement external SlytherOS adapter to read existing suite inventories, verification contract and retained reports. Use the existing approved SlytherOS runner for policy-governed checks and preserve its verdict. Never translate generic pass into SlytherOS acceptance independently.
- [x] Run uv run --locked pytest tests/unit/test_evidence.py tests/integration/test_project_integration.py -v and the complete R3 test suite. Gate: reference evidence retains the project verdict, artifact identity and completeness, with controlled stale cases detected.

Completed 26 December 2026. The [configuration guide](docs/configuration.md#verification-evidence) describes evidence queries, freshness, project links and artifact storage. The server compares the full captured inventory, including possible shadowing modules. Independent review led to regression tests for late job completion, cancellation during artifact retention and reads from verified copies.

The pinned SlytherOS runner at `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465` checked the retained Task 9 report using Python 3.15. The adapter verified 73 artifact digests and the full seven-case selection. The report recorded a pass, including the expected negative controls. The runner rejected scoped evidence for acceptance, so project approval stayed false.

The locked focused suite passed 7 tests. The complete R3 suite passed 318 tests with three skips for optional scratch XML exports. Ruff passed. The run used Python 3.12.16, Java 25.0.5.1, pinned tla2tools 1.7.4, the SANY helper and the pinned SlytherOS fixtures, with local socket access for MCP and TLC.

### Task 11. Full benchmark, portability and packaging (R4)

Files: benchmarks/tasks/verification.json, benchmarks/README.md, docs/benchmark.md, docs/compatibility.md, examples/, tests/contract/test_installation.py, CI workflow, README.md.

- [x] Add two independent specifications, one with module instantiation and one with hierarchical proof or PlusCal-generated TLA+. Validate supported language and toolchain capabilities in a matrix. SlytherOS remains the primary workload.
- [x] Tests: clean wheel/CLI installation, stdio MCP discovery, independent projects with different library layouts, unsupported versions, absent tools, and portable path/cancellation behavior. Linux is the initial production target. macOS and Windows support claims require their own integration evidence.
- [x] Run the system benchmark in section 5 with a pinned corpus and fixed conditions. Report failures alongside successful runs and capture exact hardware, SDK and toolchain versions. Run uv run --locked pytest -v and uv run --locked ruff check .; build/install the distribution in clean environments; run configured SlytherOS acceptance controls.
- [x] Publish compatibility documentation, limitations and reproducible benchmark report. Packaging/release and remote repository publication require their own authorisation.
- [ ] Deferred at the user's direction. Run the paired agent pilot and record its model, budgets and session results.

The [R4 benchmark report](benchmarks/README.md) records all 18 suite runs, the two incremental retries and the accepted tooling and interaction reports. The [compatibility matrix](docs/compatibility.md) records tested platforms, language features and toolchain limits.

## 5. Primary benchmark specification

### Corpus

SlytherOS inspected revision: bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465. The working tree was clean at inspection. Corpus inventory includes 860 TLA+ modules and 579 TLC configurations beneath models/, including experiments and tooling controls. Product suites contain 737 modules and 5,329 inventoried theorems.

| Suite | TLA+ modules | Role |
| --- | ---: | --- |
| interaction | 36 | Early functional smoke and proof dependency oracle |
| composition | 380 | Largest suite and cross-suite dependency stress |
| communication | 161 | Lemma reuse and model/proof organization |
| lifecycle | 55 | Scope and hierarchical proof workloads |
| synchronization | 90 | Model configurations and progress proofs |
| faults | 15 | Safety and negative-path reasoning |
| tooling | 32 | Positive and negative verification controls |
| experiments | 91 | Optional robustness workload, with separate coverage reporting |

The benchmark manifest records repository revision, sorted relative paths and hashes, imported library inputs, per-suite contexts, analysis capabilities and tool identity. Resolve the ordered library paths and suite dependencies used by the project. Negative controls and experimental modules have explicitly declared expectations so errors are measurable rather than treated as unexpected product coverage gaps.

The benchmark consumes an externally supplied checkout and existing formal toolchain. For the inspected revision, SlytherOS pins Java 17, tla2tools.jar 1.7.4, upstream TLAPM base 901ae51ed5224f88d43a1a02969cd9be4ed1b48d and its v1.6.0-slytheros.2 frontend. Read the actual tools/toolchain.lock.json and accepted runner policy from the selected revision. Do not download or substitute tools automatically. The recorded project runner is authoritative for SlytherOS verification.

### Reference cases

Manually validate and freeze the reference answers in benchmarks/slytheros/oracle.json before evaluating agents.

| ID | Task | Required answer or oracle |
| --- | --- | --- |
| S01 | Resolve PreserveChronology | models/interaction/ReceiveChronologyProof.tla and theorem statement |
| S02 | Find direct citations | AdvanceChronology, PublishChronology, MakeAvailableChronology, CaptureChronology, ReconcileChronology, OfferChronology, CancelChronology, ReuseChronology, NotifyChronology, StutterChronology. Track DEF references separately. |
| S03 | Reverse dependency | ReceiveSafety!InvariantPreservation explicitly cites PreserveChronology, and ReceiveSafety!Safety cites InvariantPreservation |
| S04 | Full composition graph | Sample reference paths and cross-suite imports with manually reviewed binding oracle |
| S05 | Invalidation | Modify a dependency in a disposable copy, detect affected consumers and stale evidence, then revert |
| V01 | TLC passing case | tooling/model-positive, Counter.cfg |
| V02 | TLC safety violation | tooling/model-false, FalseInvariant.cfg, AlwaysZero violation |
| V03 | TLAPS positive | tooling/proof-positive |
| V04 | False proof | tooling/proof-false |
| V05 | Omitted or missing proof | tooling/proof-omitted and tooling/proof-missing |
| V06 | Empty selection | tooling/prove-empty-selection |
| V07 | Product proof and model | interaction/prove-receivechronologyproof and interaction/model-receivebeforecutoff |

Use existing approved project commands for authoritative verification controls. Representative documented commands from the inspected SlytherOS revision:
```sh
uv run --locked python scripts/formal_checks.py prove --local --suite tooling --case proof-positive
uv run --locked python scripts/formal_checks.py controls --local --suite interaction --output build/formal/interaction
uv run --locked python scripts/formal_checks.py verify-evidence build/formal/interaction
```
Run inside a designated disposable benchmark checkout with its toolchain and project policies satisfied. Keep existing broad suite runs separate from the bounded pilot.

### System benchmark

Measure semantic oracle precision and recall, index cold-build wall time, warm query latency, incremental update wall time, peak RSS and database size. Initial proposed targets, to be confirmed after R0/R1 on a recorded 4-core/16-GiB Linux reference configuration:

- 100% precision and recall for validated supported explicit bindings, citation and expansion edges. Report unsupported and unresolved coverage separately by scope.
- Index all parse-valid configured product roots without unclassified frontend errors.
- Warm bounded query p95 at or below 250 ms across a fixed 100-query workload after a warm-up pass, excluding client/transport startup.
- Complete the interaction cold index in 30 seconds or less, and the full product corpus in 10 minutes or less, with peak indexer memory at or below 4 GiB. These are provisional performance objectives, not existing measurements.
- Incremental change A: edit a leaf module and query after refresh. Change B: edit a high-fan-out imported definition and refresh. Record invalidated contexts, peak RSS and time for both. Correctness and complete invalidation take precedence over speed.

Execute three independent cold runs per corpus, resetting the cache between runs. Warm measurements use three separate sessions of 100 predeclared queries. Measure wall time with a monotonic clock and peak process-tree memory with the same instrument for every condition. Report median and per-run range, then per-session p95 for warm queries. Keep setup, startup and tool errors separately. No result is assumed until the workload is run.

### Paired agent benchmark

Deferred at the user's direction. The paired pilot and its follow-up require a separate run. The [R4 report](benchmarks/README.md) covers the system workload and verification controls.

Decision: does the server improve correct task completion and context efficiency compared with ordinary repository navigation and existing local formal tools?

Condition A: the same model, agent harness, repository, skills, rg and configured formal commands, with the standalone server disabled. Condition B: identical environment, plus the server. This isolates the incremental value of the server. A later optional condition can add basic CodeGraph TLA+ indexing if it becomes available.

Pilot: six matched tasks, one independent fresh session per task per condition, for twelve sessions total. Cover symbol location, lemma discovery, direct dependencies, reverse impact, proof-context recovery and verification-result diagnosis. Before running, freeze expected answers, scoring criteria, session budget and randomised condition order. Use equal task budgets and fresh disposable workspaces; an index warm-up is performed before agent session timing and measured separately. Fix the model, reasoning level, tool permissions and source/toolchain revisions. Record session ID, condition order, tool calls, input/output tokens including tool results where reported, elapsed time, correctness, checks, failures and cost.

For follow-up, if the pilot establishes a usable measurement, expand to twenty distinct representative tasks, three independent sessions per task and condition, for 120 sessions, subject to a separately specified cost limit. Block by task and randomise A/B order. Include previously unseen tasks and at least two independent project layouts in a separate portability set.

Correctness: a navigation response passes only when required qualified references and source locations match the validated oracle. A proof repair passes only when the preapproved expected property and definitions are preserved, the diff is in scope, and the selected verification plus required project controls succeed. Blind scoring should use the task's frozen answer rubric. Preserve failures and timeouts as failures. Compute completion rates over all sessions. Report median paired token/time changes on matched successful sessions, the number of excluded pairs and total tokens consumed by each condition including failures. Assess variation using task-level paired results.

Proposed product gate: all semantic oracle cases pass, completion rate meets or exceeds baseline, median paired input-plus-output token reduction is at least 25%, and no task passes by weakening its required verification. Refine the cost budget and targets after the pilot. Performance improvements remain specific to the tested tasks and conditions.

## 6. Requirement traceability

| Requirements from the agreed design | Implementation tasks |
| --- | --- |
| WS-01–WS-06 workspace discovery, isolation, change detection, persistence, snapshot identity | 1–3 |
| SEM-01–SEM-06 symbol resolution, imports, substitutions, scopes, spans, diagnostics and completeness | 0, 2–4 |
| PRF-01–PRF-04 proof indexing, references, dependencies and impact | 2, 4, 6 |
| PRF-05 lemma discovery | 6 |
| PRF-06 actual obligation context | 9 |
| PRF-07 proof completion and failures | 9, 10 |
| VER-01–VER-03 SANY/TLC and counterexamples | 2, 8 |
| VER-04 TLAPS targets | 9 |
| VER-05–VER-07 jobs, artifacts and project toolchains | 8–10 |
| EVD-01–EVD-05 identity, freshness, links and evidence distinctions | 9, 10 |
| MCP/CLI delivery and portable distribution | 5, 6, 8–11 |
| Primary and portability benchmarks | 7, 11 |

## 7. Review focus

Pay particular attention to five failure classes throughout independent implementation review:

1. Instance substitutions, duplicate module names and binder shadowing produce incorrect symbol identity. Tasks 0–2 cover small independent fixtures and validated source locations.
2. Dependency invalidation misses a library change, rename or in-flight source modification. Task 3 checks closure and atomic publication.
3. Implicit proof hypotheses or incomplete semantic coverage cause misleading dependency claims. Tasks 4 and 6 check provenance and bounded results.
4. Proof execution ends with incomplete, omitted, cached, invalid or empty obligations. Tasks 9 and 10 check explicit outcomes and evidence freshness.
5. Concurrent or cancelled jobs leave processes, work directories or incorrect final state. Task 8 checks process-tree cleanup, isolation and cancellation idempotence.

Primary open decisions before implementation: repository name/hosting and project license. The proposed stack, API bounds, Linux initial target and benchmark thresholds should be reviewed as part of implementation approval. R0 will validate the semantic frontend and report the required coverage before R1 starts.

## References

- SANY and TLC integration APIs: https://github.com/tlaplus/tlaplus/blob/master/USE.md
- Official MCP Python SDK: https://github.com/modelcontextprotocol/python-sdk
- MCP server tools: https://modelcontextprotocol.io/specification/2026-07-28/server/tools
- TLAPM obligation completion and strict-mode behavior: https://github.com/tlaplus/tlapm/issues/287
- SlytherOS sources at the inspected revision: models/interaction/ReceiveChronologyProof.tla, models/interaction/ReceiveSafety.tla, models/interaction/inventory.json, models/tooling/inventory.json, models/composition/inventory.json, models/verification-contract.json, tools/toolchain.lock.json, tools/formal/README.md, scripts/formal_checks.py and docs/development.md.

