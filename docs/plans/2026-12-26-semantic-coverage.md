# Improve semantic coverage in the SANY index

Date 26 December 2026. Investigation, implementation and benchmark results.

The [R4 benchmark](../../benchmarks/README.md) indexed 737 product roots and passed its navigation oracle. Every context reported partial coverage. The follow-up adds [per-context coverage details](../mcp-tools.md), recovers verified operator and proof locations, and links generated symbols to source declarations where SANY supplies a verified origin.

## Implementation results

The [follow-up benchmark](../../benchmarks/slytheros/coverage-results.json) passed all 1,800 timed queries across 18 fresh builds of the pinned corpus. Both incremental edits passed on the first attempt. The leaf edit reanalysed one root and the import edit reanalysed 33. Both preserved historical evidence and marked it stale. The locked test suite passed 330 tests with three skips for optional XML exports. Ruff passed.

The CLI and MCP now report `coverage_details` for each analysed context. Of 737 contexts, **257 have complete bindings and 428 have complete instance identity**. All 737 still have partial locations because each contains at least one application span. The overall status remains partial. A semantic analysis version change refreshes cached batches at equal coverage and invalidates old cursors.

| Emitted edges per round | R4 exact tokens | Follow-up exact tokens | Follow-up application spans |
| --- | ---: | ---: | ---: |
| Ordinary references | 8,448,493 | 13,387,870 | 1,132,075 |
| Proof citations | 1,013,619 | 1,013,761 | 0 |
| DEF expansions | 962,916 | 964,590 | 0 |

Exact ordinary reference locations rose from **58.19% to 92.20%**. The Java helper supplies immediate syntax children for supported operators and qualified members. The adapter checks source bounds and spelling before recording a token and retains the full application span. Of the remaining application spans, 1,118,907 target built-ins. The counts include repeated imports and exclude substitution-value edges.

The proof selector in ReceiveInvocationMath now resolves to step `<1>5`. Ordered DEF matching preserves separate occurrences, including USE and HIDE directives. The 837 collapsed expansion edges became 1,674 exact sites counted across contexts. A source check confirmed both positions for all 25 repeated names across six files. The audit found zero missing edge locations, unresolved references or dropped body references. The 148 DEF location diagnostics disappeared.

Generated symbols retain their INSTANCE site and gain a source declaration link when SANY supplies a verified origin. The 6,786 ambiguous instance paths in 309 composition contexts remain explicit. Binding coverage stays partial in the 480 contexts with instances because generated bodies can be skipped. The audit measures emitted edges and cannot establish that every authored occurrence was emitted.

The median sum of six cold builds was 583.14 seconds, compared with 581.35 seconds in R4. All three rounds met the 600-second target. The sum of median suite database sizes grew from 3,546 to 3,735 MiB. Composition warm p95 was 350.7–354.5 ms against a 250 ms target. Peak process RSS reached 4.68 GiB for composition and 5.00 GiB for communication against a 4 GiB target. The first session of each suite ran the audit after timed queries. Process time and peak RSS include that audit. Host load varied between runs.

## Why every context was partial in R4

The [SANY adapter](../../src/tla_mcp/adapters/sany.py) marks a context partial when any non-substitution reference, citation or expansion lacks a token span, when any instance exists, or when an analysis warning, error or missing declaration location occurs. The decision includes imported and bundled modules. An application span can cover a whole expression even when SANY supplies the exact target UID.

The [query layer](../../src/tla_mcp/queries.py) carries the selected contexts’ status into each page. An exact result can therefore be returned with partial coverage. This matters for a reverse-impact query because an empty answer cannot establish absence if relevant edges may be missing.

## Measured baseline

I replayed the [pinned corpus](../../benchmarks/slytheros/corpus.json) once with the R4 Java 17 helper, library order, JAR and TLAPS source. I counted the edges and diagnostics in each adapter batch before publication. The replay reproduced all 737 partial statuses, all 8,003 coverage limitation diagnostics and all 148 DEF location diagnostics. It reported no unresolved references, dropped body references or frontend errors.

**All 737 contexts contained at least one built-in reference with an application span.** That condition alone is sufficient to mark every context partial. Of the 6,071,452 application spans on ordinary reference edges, 5,998,989 (98.8%) targeted built-ins. The rest targeted standard-module or project symbols. These counts include repeated imports across contexts. They exclude substitution-value edges, as the adapter does.

| Suite | Contexts | Built-in application | Any instance | Instance ownership gap | Missing DEF location | Imprecise citation |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Interaction | 36 | 36 | 0 | 0 | 0 | 0 |
| Composition | 380 | 380 | 354 | 309 | 65 | 63 |
| Communication | 161 | 161 | 107 | 0 | 72 | 79 |
| Lifecycle | 55 | 55 | 0 | 0 | 0 | 0 |
| Synchronization | 90 | 90 | 19 | 0 | 11 | 0 |
| Faults | 15 | 15 | 0 | 0 | 0 | 0 |
| Total | 737 | 737 | 480 | 309 | 148 | 142 |

Columns count contexts and overlap. Only 23 roots declared instances themselves. The other 457 affected contexts inherited them. The 8,003 coverage diagnostics break down into 737 span notices, 480 instance notices and 6,786 warnings about individual generated symbols without a full instance context.

**221 contexts had only ordinary reference span limitations.** Another 78 had those limitations plus an instance notice, with no ownership, citation or DEF gap. Even perfect ordinary reference locations would leave 516 contexts partial under the current rules. This is a bound on the effect of that change alone.

| Edge kind | Exact token | Application | Missing |
| --- | ---: | ---: | ---: |
| References | 8,448,493 | 6,071,452 | 0 |
| Citations | 1,013,619 | 142 | 0 |
| DEF expansions | 962,916 | 0 | 837 |

For ordinary references to project symbols, 8,216,947 of 8,226,041 edges had exact tokens (99.89%). The 837 missing expansion locations trace to 25 repeated names in 21 clauses across six modules. Each name appeared twice in its clause. All 142 imprecise citation edges trace to the same parameterized proof selector in models/communication/ReceiveInvocationMath.tla at line 41. These are small, concrete regression cases with a large reach through imports.

The counts describe emitted edges. They cannot establish that every authored occurrence was emitted. For example, a repeated DEF target with no span can collapse into one edge.

### Baseline controlled checks

Both SANY readers produced the same coverage transitions with Java 17 and tla2tools 1.7.4. Each row used a fresh workspace.

| Source change | Result | Explanation |
| --- | --- | --- |
| Define X as TRUE and Y as X | Complete | Both references have token spans. |
| Change Y to X = TRUE | Partial | The equality has a resolved edge and an application span. |
| Import X from a library and use Y == X | Complete | The import and use resolve. |
| Change only the library definition to X == TRUE = TRUE | Partial | The library’s equality affects the importing context. |
| Use A == INSTANCE L and Y == A!X | Partial | The instance alone triggers the flag, even with no imprecise reference edges. |
| Add EXTENDS Naturals to a module containing X == 1 | Partial | The bundled Naturals module contains application spans. |
| Repeat a name in BY DEF X, X | Partial | Both occurrences bind to X. The adapter cannot locate either uniquely with its current rule. |

The [prefix matcher](../../src/tla_mcp/adapters/sany.py) recognizes identifiers at the start of a span. It cannot locate an infix operator inside the expression. In models/interaction/ReceiveChronologyProof.tla at line 7, the theorem and its ten direct citations and two DEF targets match the oracle. The same theorem has application spans for conjunction, implication, action brackets and the prime operator.

The [DEF matcher](../../src/tla_mcp/adapters/sany.py) requires a unique textual match in the clause. The [edge builder](../../src/tla_mcp/adapters/sany.py) then keys locations by owner and target. For example, the clause in models/synchronization/AdmissionExecutionServiceConsumerProof.tla at line 24 lists AEActual!TEVars twice. Both occurrences are meaningful source sites. The existing set of edges can collapse them when neither has a span.

## Original implementation plan

### 1. Measure the gaps and expose their scope

Add an opt-in audit to the benchmark that counts contexts and edges separately. Reproduce the baseline above with `prepare_corpus`, `suite_config`, `capture_workspace` and `SanyAdapter.prepare` using the [R4 settings](../../benchmarks/slytheros/system-results.json). Count the batch edges of kinds references, cites and expands, excluding detail `substitution_value`. Group by span kind, target kind and source origin. Report distinct source sites separately from repeated appearances through imports. Count instance sites, unresolved instance paths and dropped body references independently. Store compact counts and a bounded set of examples per cause.

Keep the existing completeness field conservative. Add separate coverage information for binding discovery, source locations and instance identity to the shared CLI and MCP response. An exact returned location should be visible even in a partial context. Only claim exhaustive results when the relevant graph is known to be complete. Missing edges, dropped references, unresolved imports and ambiguous instance ownership must remain explicit.

Verify the controlled cases above, ambiguous selectors, incomplete graphs and empty reverse queries. Keep coverage independent of page and depth limits. Check that the two transports return the same data. Preserve the existing response contract or version it if the additional fields require a change.

### 2. Recover operator locations from SANY syntax

Start with infix, prefix and postfix operators. The [Java helper](../../tools/SanyGraph.java) previously emitted the location of the entire application. In a local Java 17 probe, the syntax tree for `Check(x) == (x + 1 = 2) /\ (x = 1)` supplied separate operator nodes at columns 16, 20, 25 and 31. The same probe exposed empty syntax nodes with invalid coordinates. Validate the syntax node kind, source file, bounds and spelling against staged source before upgrading a span.

Keep the semantic target UID from SANY. Use the syntax tree for position only. For repeated operators, use the immediate operator child rather than a search through the text of the expression. For generated nodes such as QED markers or list constructors, record the actual source construct and classify generated edges explicitly. Some constructs have no single operator token. Preserve useful application spans for those cases.

Use a versioned helper protocol and retain support for the previous stream. Keep XML conservative when it cannot prove a token position. Test nested expressions, operator aliases, repeated symbols, comments, tabs, strings, primes, record selection, function application and bundled standard modules. Check the exact token slices and resolved identities under both frontends.

Include parameterized instances in the location tests. At models/composition/CompositionSemaphoreFamily.tla line 127 the source spells `SF(object)!SemTakeAt(call,entry)` and the resolved symbol is `SF!SemTakeAt`. The matcher cannot find that literal prefix. Record the member token and preserve the full application separately. Do not treat the instance argument as part of the member name.

### 3. Preserve proof occurrences

Match DEF entries in order within the specific proof clause. For the Java helper, test pairing each semantic target with its corresponding syntax child. A probe with BY DEF A!X, A!X returned two targets with the same UID and distinct syntax nodes. For XML, use the ordered list only after validating the entire sequence against the source. Keep unknown spans when the order or spelling is ambiguous.

Use occurrence identity in both expansion edges and proof outlines. Test repeated targets in one clause, repeated targets in separate clauses, BY ONLY, USE and HIDE, unnamed steps and qualified names. Inspect parameterized proof selectors separately. For example, the fact at models/communication/ReceiveInvocationMath.tla line 41 applies a proof step and SANY exposes a LAMBDA target. Confirm the intended binding before treating its application as a direct citation.

### 4. Recover instance provenance

Keep the generated symbol and its INSTANCE site. Add a separate origin link to the source declaration using SANY’s getSource() where verified. A Java probe resolved A!X to its original definition in LibCov while preserving the instance site in Cov. Test named, anonymous, nested and LET instances, default substitutions and two instances of one declaration with different substitutions.

Retain a partial instance diagnostic when the path or substitution is ambiguous. Check that generated copies do not multiply authored edges or merge distinct instances. Keep the current instance site available to clients that rely on it.

### 5. Refresh and verify

The [index](../../src/tla_mcp/index.py) can reuse an unchanged partial batch. [Publication](../../src/tla_mcp/adapters/sqlite_store.py) retains equal-ranked batches. A change in the Java helper digest already changes the snapshot. For Python-only mapping changes, version the semantic analysis inputs so old partial batches cannot hide improvements. Test existing databases, interrupted refresh, stale evidence and cursor invalidation. Avoid changing verification freshness solely for a navigation-only improvement.

Run the locked test suite and Ruff, then repeat the pinned six-suite benchmark and both S05 edits. Require all 737 roots, the existing oracle and the new hand-checked locations to pass. Compare exact authored token coverage and missing instance paths against the baseline. Report unresolved cases separately. Check memory, build time, query p95 and database growth against the [R4 results](../../benchmarks/slytheros/system-results.json). Do not trade away binding correctness to raise the complete-context count.
