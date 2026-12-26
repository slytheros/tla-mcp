# Coverage for a navigation query

26 December 2026. Follow-up to the [semantic coverage benchmark](2026-12-26-semantic-coverage.md#implementation-results).

## Implementation and results

The CLI and MCP now return [query coverage](../mcp-tools.md#reading-query-coverage) for search, definition, references, dependencies and impact. The version 3 helper records completed body scans. The index retains known endpoints of dropped references, skipped owners and verified instance paths. The concise option omits routine context diagnostics. For direct dependencies, the relationship filter applies before pagination.

The [full benchmark](../../benchmarks/slytheros/query-results.json) indexed 737 roots in each of three rounds. All 1,800 timed queries passed the source oracle and matched the [expected coverage](../../benchmarks/tasks/query-coverage.json). The 24 distinct cases produced 1,725 complete results and 75 partial results. All 75 were S03 impact searches with conservative dependencies and a depth limit. The benchmark found no false claims of completeness or unnecessary partial warnings on these cases. The context-level status remained partial for all 737 roots.

The ten additional checks per round passed. They covered an empty reverse search with scan evidence, five known references to Communication!CommRetire with a skipped-body warning, five theorem selectors and three nested paths to CommunicationOrder!Winner. Composition coverage warnings fell from 7,520 to 734 per round as the 6,786 ambiguous instance paths resolved. Forward queries can project direct built-in and simple single-name substitutions from a verified single-level instance. More complex generated bodies still qualify the search.

Both incremental edits passed. The leaf edit reanalysed one root and the import edit reanalysed 33. The [project reports](../../benchmarks/slytheros/query-verification-results.json) passed all 46 tooling and 73 interaction controls. The locked suite passed 333 tests, with three skips for optional XML fixtures. Ruff passed.

The median sum of six cold builds was **634.49 seconds** against the 600-second target. The three rounds took 635.57, 634.49 and 619.31 seconds. Composition warm p95 ranged from 356.87 to 396.28 ms against a 250 ms target. Peak process RSS reached 4.56 GiB for composition and 4.51 GiB for communication against a 4 GiB target. The median serialized response was 1,583 bytes and the largest was 35,813 bytes. These sizes exclude transport framing. The benchmark used concise responses and direct relationship filters, so the query timings describe a different request shape from the previous run. The first composition build shared the host with tests and project controls.

**Measure what the agent can conclude from this answer.** A resolved reference can be useful even when its location covers an expression. A search can return exact matches and still miss a consumer. The number of fully covered roots is a maintenance statistic.

## What the agent needs

| Question | Evidence to return | When to qualify the answer |
| --- | --- | --- |
| Where is this defined? | Declaration, source range and selected context | Multiple candidates, missing declaration or stale source |
| What does this theorem cite or expand? | Direct edges from the selected theorem, with the proof sites | Incomplete proof extraction or an unresolved selector in that proof |
| Where is this operator used? | Resolved occurrences and their source ranges | Missing references in a possible consumer, including skipped generated bodies |
| What could this change affect? | Paths and the first conservative relationship on each uncertain path | Missing dependencies, uncertain links or traversal cut off at the requested depth |

For example, the benchmark asks for the citations of `ReceiveChronologyProof!PreserveChronology` in ReceiveSafety. The agent needs the ten direct citations and two DEF targets, with their locations. A tuple in an imported module has no bearing on that answer. A dropped reference in the theorem itself does.

## Design and implementation plan

1. **Use the evidence already available.** In [the shared query layer](../../src/tla_mcp/queries.py), keep the existing context fields for compatibility. Add a short query summary identifying the selected subject, operation, scope and whether the requested search is exhaustive, partial or unknown. Use existing edge provenance and ranges for individual matches. An application range is sufficient to read an expression. A token is required for a token-level edit. Keep page and depth limits visible. A page with a continuation cursor cannot establish absence.
2. **Scope the reasons.** For forward dependencies, inspect the owners reached within the requested depth. For direct proof queries, inspect the selected proof and the requested relationship. For reverse references and impact, consider every possible consumer in the selected scope, including consumers missing from the graph. A missing edge cannot be discovered by walking the edges that survived. Keep a scope-wide warning when the affected owner or target is unknown. A stale snapshot, ambiguous selector or unavailable index must remain explicit.
3. **Add evidence only where needed.** The current [adapter](../../src/tla_mcp/adapters/sany.py) aggregates warnings at context level. Record the affected owner and relationship for dropped references, unresolved selectors and skipped instance bodies. Keep an explicit unknown scope for old or unlocalized diagnostics. Use the existing proof outlines and graph before adding storage. An absent warning alone cannot establish exhaustiveness. Require positive evidence that the relevant declarations or bodies were analysed.
4. **Keep the default response short.** Show a reason when a limitation affects the requested result and point to the affected symbol or source site when known. Retain detailed counts for workspace status and the benchmark audit. If reducing the existing navigation payload would break a client, make the concise view opt-in. Verify identical behavior through CLI and MCP.
5. **Prioritize fixes that change an answer.** Start with the five theorem applications below. For instance queries, use verified substitution paths when they disambiguate a member. Expand generated dependencies when the query needs them and the substitutions can be verified. Keep ambiguous cases explicit. Defer general token refinement until a task requires it.

## How to verify the change

Use the [navigation cases](../../benchmarks/tasks/navigation.json) and [source oracle](../../benchmarks/slytheros/oracle.json). Check the answer and the scope of its claim together.

- S01 should locate the declaration even when unrelated imports have application spans. S02 should expose the direct proof facts and DEF sites. Check a variant with a missing citation in that proof.
- S03 should identify the reachable consumers and show where the depth limit stops traversal. S04 should keep the correct cross-suite targets and exclude the wrong local binding.
- Compare a known empty search with one where a consumer's body was skipped. Only the first can establish absence within its declared scope. Repeat with an unrelated missing body, a second instance with different substitutions and an unavailable context.
- Repeat across pages, historical snapshots and old databases. Check that ambiguity, stale inputs and conservative links remain visible.

Count correct answers, justified exhaustive searches, unsupported claims of completeness and unnecessary warnings per query. Require zero false claims of completeness in the controlled cases. Measure response size and warm latency on the existing workload. Run the locked tests, Ruff, the pinned benchmark and both incremental edits before accepting changes to navigation behavior.

## Baseline evidence behind the priorities

The [follow-up results](../../benchmarks/slytheros/coverage-results.json) show 1,132,075 application spans per round. I reconciled the original adapter counts with the new totals for all 737 roots and checked a separate replay of 157 roots. The breakdown is useful for deciding where to spend engineering time.

- **1,118,907 built-in references** include set literals, tuples, conjunction lists, proof keywords and generated update paths. A range such as `![s]=t` identifies the update. SANY also emits a generated sequence at that site with no separate sequence token. Keep the range for navigation.
- **13,101 comparisons** use `<=` or `>=` where SANY reports `\leq` or `\geq`. The helper already supplies their operator ranges. The spelling check can accept these aliases when token precision matters.
- **67 theorem references in 19 roots** point to synthesized LAMBDA nodes. Four source sites apply an instance-qualified WitnessExistence theorem. The fifth applies ServiceOutputAfter at CommunicationServiceAdvanceFacts line 19. A Java probe confirmed that SANY supplies the intended theorem through `subExpressionOf` at all five. Verify the selector and instance against that UID and preserve the argument dependencies.
- **6,786 instance warnings in 309 roots** trace to FamilyKernel!EO, FamilyObservation!EO and KernelProof!EO. Each path contributes 18 symbols. The first occurs in 309 roots, the second in 51 and the third in 17. The last two groups also contain the first path. SANY supplies ordered substitution wrappers for the outer site and the inner EO declaration. Use those sites and the verified origin to resolve the path. The helper skips generated bodies, so a known path alone cannot establish exhaustive impact.

The 257 roots without instances already report complete bindings. The 480 with instances need more specific evidence for queries involving generated dependencies. Neither number gives the success rate of an agent's navigation requests.
