# SlytherOS benchmark

The [R4 report](../benchmarks/README.md) covers the six product suites, both incremental edits and the tooling and interaction controls. The paired agent pilot is deferred. The earlier Task 7 measurements below describe the navigation baseline.

## Reproduce the system workload

Run from the repository root on Linux with the locked Python environment, Git, an approved Java executable, the pinned tla2tools JAR and the pinned TLAPS source. Supply an existing checkout and tools. The runner performs no downloads.

```sh
revision=bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465
git clone --shared --no-checkout /path/to/SlytherOS /tmp/tla-mcp-corpus
git -C /tmp/tla-mcp-corpus checkout --detach "$revision"

uv run --locked python -m benchmarks.runner \
  --root /tmp/tla-mcp-corpus \
  --java /usr/bin/java \
  --jar /path/to/tla2tools.jar \
  --tlaps /path/to/TLAPS.tla \
  --sany-helper /opt/tla/sany-graph.jar \
  --processes --workers 8 --java-heap-mib 1024 \
  --module-timeout 120 --run-timeout 2400 --runs 3 \
  --output .tla-mcp-state/benchmark-1
uv run --locked python -m benchmarks.report .tla-mcp-state/benchmark-1 > system-results.json
```

[Build the direct SANY helper](configuration.md#direct-sany-graph-helper) with Java 17 first. The default suite list covers all six product suites. The report command expects the complete schedule. To isolate composition, add `--suites composition` and read the runner's `summary.json`.

Add `--coverage-audit` to collect coverage details after the first timed query session of each suite. The audit groups edges by kind, precision, target kind and source origin. It counts distinct source coordinates within each group and retains one example. These counts distinguish shared imports from repeated appearances in different contexts. The audit runs outside the cold build and warm query timers. The outer worker time and sampled process peak include the audit. Use the [coverage plan](plans/2026-12-26-semantic-coverage.md) for the baseline and controlled examples.

Add `--query-coverage` with a version 3 or 4 helper to run the [query coverage checks](../benchmarks/tasks/query-coverage.json). This mode uses concise responses and explicit relationship filters for the direct dependencies in S02 and S04. It checks each timed answer against the frozen source facts and expected query status. Additional checks outside the timers cover an empty reference result, a reverse search with skipped instance bodies, five theorem selectors and three nested instance paths. The report includes response sizes in bytes of JSON serialized from the service response, excluding MCP framing. These timings reflect the selected query mode. The [query plan](plans/2026-12-26-full-context-coverage.md) describes the scope of each claim.

Use `--profile` with a freshly compiled graph helper and a fixed heap to measure phases and count distinct imported bodies. The worker records SANY resolution, Java traversal and emission, Python decoding and conversion, binding comparison, staging and publication. Worker totals overlap. Use the wall milestones and build time for elapsed time. A helper without timing support omits the Java phase breakdown.

The profile groups bodies by source declaration and content, then refines the groups by resolved imports, lexical bindings, instance paths and substitutions. It reports logical imported references, physical occurrences and SQLite page usage. Profiling reads the published index after the timed queries. With `--query-coverage` it also measures default responses separately. Compare ordinary runs for peak memory and use the profile for attribution.

The manifest and each run request record the helper JAR path and SHA-256. The manifest also includes the Java source hash. The worker verifies the helper digest before indexing. The log records each completed root and the transition to publication.

The output path must be new and outside the corpus. The outer timeout applies to each worker, including setup and queries. A failed run remains in the summary with its process time and sampled peak memory. Use a disk with space for the SQLite database and write-ahead log. Allow space for the private staging database, destination database and WAL during publication. Use `--suites interaction composition` for the two initial workloads, or `--incremental-only` for the two edits. Use `--composition-probe` to measure the S04 root separately with its imported libraries. The probe covers one root out of 380. Each selected suite runs three times by default. A single run with `--runs 1` is useful for a smoke test.

The pinned [corpus specification](../benchmarks/slytheros/corpus.json) fixes the revision, input digest and TLAPS digest. The runner reads the JAR digest from the checkout's toolchain lock. It checks Git status, the input set and all tracked hashes under `models/`, plus the toolchain lock and formal runner. Each run stages a verified copy of TLAPS. No project script is executed.

The input manifest covers 860 TLA+ modules and 579 configurations. The six product suites contain 737 roots. Tooling has 32 control roots and can be selected explicitly. The 91 experimental modules have no suite inventory and are recorded separately. Expected failures in the control inventories belong to verification runs. Navigation measures whether SANY can index the source.

Each suite gets its own database. Root modules resolve first in their own directory. The adapter follows the inventory's authored imports, sorts the required external suites as the project runner does, and appends the staged library. Composition uses communication, lifecycle and synchronization. Faults is declared as a dependency but has no reachable import in this revision.

## Results and replay

- `manifest.json` contains sorted paths and hashes, per-suite roots and search order, negative controls, tool identities, workload and implementation hashes, platform and CPU affinity.
- Each `*.request.json` records the run parameters. The matching `*.json` retains process status, elapsed time, memory, coverage, query answers and scores. The worker's response and log remain available for diagnosis. A timeout preserves any finished build. Each run starts with an empty index directory, which the supervisor removes after saving the results.
- `summary.json` reports build medians and ranges, per-session p95 and the incremental measurements. Replay with the same revision, library, tool hashes, workload and worker settings, using a fresh output directory. Runtime snapshot IDs include absolute paths, so compare input digests and qualified source facts across directories.

Build time includes index refresh and the published workspace status check. Setup and worker startup are outside this interval. A cold run resets the index cache. The operating system's file cache is shared. With `--processes`, Python workers analyse and stage batches in separate processes. The default uses threads. The Linux supervisor samples summed resident memory for the isolated process group every 50 ms, including Java subprocesses. This is a sampled peak. Shared pages may count more than once. Database size includes SQLite sidecars present when the build returns.

The [navigation workload](../benchmarks/tasks/navigation.json) fixes the cases and their order. Each worker warms each case once and cycles through the list for 100 timed service calls. The reported p95 is the 95th ordered sample. Timings include source freshness checks and exclude MCP transport. The other four product suites currently exercise module definitions. The interaction and composition workloads also test proof and operator edges. These repetitions measure latency on this specific query mix.

The [oracle](../benchmarks/slytheros/oracle.json) fixes expected answers from the pinned source. S01 checks the full theorem excerpt. S02 checks ten direct citations and two DEF expansions separately, including exact token spans. S03 checks both reverse citations. S04 checks three cross-suite references and forbids a local binding for the imported operator. Scores use sets so repeated answers cannot inflate precision or recall. An exact match on a checked binding can coexist with partial context coverage. An empty result after filtering a partial graph cannot establish absence. Graph queries with missing or ambiguous selectors also fail the check. The run fails on unavailable roots, frontend errors, stale inputs, invalid answers or truncated pages.

S05 applies each edit in a separate disposable copy. Before timing the refresh, the runner submits a SANY verification job for the original module. It checks the analysed roots against the frozen inventory closure and the previous index's recorded consumers. It checks both declarations, the historical snapshot's stale flag and the same job's evidence changing from current to stale. The runner restores the original bytes in a finally block.

## Imported body sharing

The final comparison used the pinned 737-root corpus, the concise query workload, three rounds and a 1 GiB JVM heap. The original index ran with eight processes. The updated index ran with six and four. All 1,800 timed answers in each comparison matched the baseline facts and coverage status. Both edits preserved historical lookups and reanalysed one and 33 roots respectively.

| Configuration | Median six-suite build (s) | Build range (s) | Composition warm p95 (ms) | Highest sampled RSS (GiB) |
| --- | ---: | ---: | ---: | ---: |
| Original, eight workers | 718.5 | 666.5–771.4 | 399.2–646.4 | 4.98 |
| Updated, six workers | 531.7 | 526.9–558.3 | 289.8–293.2 | 4.06 |
| Updated, four workers | 599.5 | 599.4–604.1 | 292.7–293.6 | 3.38 |

Four workers stayed within the 4 GiB limit in all runs. Six exceeded it once during composition. The 600-second guide was close to the four-worker median. Composition remained about 43 ms above the 250 ms warm query guide. The leaf and import refreshes took 9.3 and 29.2 seconds with four workers, compared with 13.8 and 30.7 seconds in the original run.

The capture comparison alternated the two path checks ten times per suite and verified identical contexts and snapshots. Median composition capture fell from 548.5 to 449.8 ms under concurrent load. Communication fell from 118.4 to 97.1 ms and interaction from 27.0 to 23.1 ms. Capture includes hashing the candidate files and tools for freshness. The comparison runs experienced different host loads, so the build and query differences include the change in worker count and contention.

The composition profile covered 380 roots. It counted 597,875 imported operator bodies and 5,199 distinct declarations. Checking resolved imports, lexical bindings, instance paths and substitutions left 5,199 groups on this corpus. Of the bodies, 387,907 had enough evidence for the pilot's binding checks. The pilot also requires at least eight reference sites and contiguous runs for each target.

The published index held 1,412 shared bodies with 45,208 occurrences and 3,733,260 context bindings. The coverage audit counted 12,377,991 logical imported edges. Counting ordinary rows and each shared occurrence once gave 5,045,098 physical occurrences, a 59.2% reduction. The database fell from 3,117,084,672 to 2,820,173,824 bytes compared with the six-worker capture-only run.

| Target kind | Logical imported edges | Physical occurrences |
| --- | ---: | ---: |
| Built-in | 4,957,861 | 1,792,064 |
| Bound names | 259,601 | 259,465 |
| Parameters | 2,514,140 | 726,248 |
| All other targets | 4,646,389 | 2,267,321 |

These counts cover imported references, citations and expansions. They exclude substitution values and bundled modules. The three named kinds account for 55.1% of the physical total. The earlier audit grouped lexical references by scope. The table uses target kinds, which can also include module parameters.

The six-worker profile recorded 1,546 worker seconds in SANY resolution, 152 in Java traversal, 481 in Python decoding and 863 in conversion. Binding comparison used 117 worker seconds. Staging writes took 164 worker seconds. Publication took 66.8 seconds of elapsed time, including 54.5 seconds for copying and 6.5 seconds for index creation. Worker times overlap. This profile ran alongside the eight-worker comparison.

Three paired runs on `CompositionJointRecipientActivationProof` matched all 126,328 ordered edges and all coverage gaps after remapping IDs. The version 4 stream was 178,858 bytes smaller. Timing varied across runs, with no clear reduction in conversion time. SANY resolution remained the largest phase. The pilot therefore verifies the extracted bindings before sharing.

The remaining ordinary edge tables and their two adjacency indexes occupy about 504 MiB. The shared occurrence table occupies 4.6 MiB. A second encoding would need to preserve both indexed query directions and ordered results. The pilot keeps the existing encoding. Converting 64-character symbol IDs to 32-byte values would save about 64 MiB in the symbol column before index effects. Repeated resolved workspace sources account for about 136 MiB of input bytes. This estimate excludes unused candidates and external libraries. The profile leaves binary IDs and source cloning for separate evaluation.

## Project controls

Use a fresh disposable checkout with the exact revision above, the SlytherOS Python 3.15 interpreter and its locally built prebuilt-distribution image. The pinned project's [acceptance policy](../benchmarks/slytheros/verification-results.json) and runner determine the verdict. The project verifies the image and backend hashes before running. Use the local image selected by `--local` for this revision.

```sh
uv run --locked python -m benchmarks.verification \
  --root /tmp/tla-mcp-corpus --python /absolute/path/to/slytheros-python --run \
  > verification-results.json
```

The command runs `scripts/formal_checks.py controls --local` for tooling and interaction, then invokes the project's `verify-evidence` on both reports. Omit `--run` to recheck retained reports. The [verification workload](../benchmarks/tasks/verification.json) binds the nine selections to the inventories. Negative controls pass when the project observes the specified failure. A scoped report cannot establish project acceptance. These two suites establish acceptance only for their own reports.

## Deferred paired pilot

```sh
uv run --locked python -m benchmarks.pilot
uv run --locked python -m benchmarks.pilot --sessions /path/to/sessions.json > pilot-results.json
```

The first command prints the [six tasks](../benchmarks/tasks/pilot.json), their fixed condition order and the hashes for the task file and oracle. The second scores locally collected sessions. The pilot has no approved execution budget. No agent sessions have run.

Before collecting results, freeze the model, reasoning level, harness, tool permissions, toolchain and equal per-session limits. Supply each session a fresh disposable workspace. Use identical repository tools in both conditions and add the server in B. Keep the oracle outside the agent workspace. Time index warm-up separately. The six tasks cover location, lemma discovery, direct dependencies, reverse impact, proof context and verification-result diagnosis.

Session input is a JSON object with `pilot_id`, `revision`, `pilot_sha256`, `oracle_sha256`, `model`, `reasoning`, `harness`, `permissions`, `toolchain`, `budget_approval`, `session_budget` and `sessions`. The budget has positive `seconds`, `tokens` and `cost` limits. Use the same currency for all sessions.

Each entry in `sessions` supplies `case_id`, `condition`, `session_id`, `workspace_id`, `status`, `facts`, `warmup_seconds`, `elapsed_seconds`, `cost`, `input_tokens`, `output_tokens` and `tool_calls`. Use null for an unavailable token count. Preserve the observed answers and failure details. The accepted statuses are `ok`, `timeout`, `error`, `cancelled` and `budget_exceeded`.

Completion rates count every session. Median reductions use only successful A/B pairs for the same task and pilot. Each reduction is `1 - B/A`. The report shows excluded pairs, missing token counts, per-pair results and recorded token totals including failed sessions. A partial schedule remains marked incomplete.

## Composition timeout investigation

The original index retained every completed graph and every worker result until it began publication. The two timeouts happened before a completed build was recorded. The original worker did not log per-root timings, so those records alone cannot identify the exact stage at the deadline.

A separate single-root profile on the pinned corpus measured `CompositionChannelEnterAtPreservationProof`. The exporter wrote 145,777,421 bytes of XML. The resulting graph contained 10,841 symbols and 293,092 edges. SANY checking and export took 11.65 seconds, XML parsing took 15.67 seconds, graph construction took 11.43 seconds and SQLite insertion took 13.19 seconds. These are individual phase timings from a diagnostic run with a rolled-back insert.

The index now stages validated batches as workers finish. The private database contains plain tables. The main database builds its indexes, checks foreign keys and advances the head in one transaction after source revalidation. Workers return only a completion signal. The process option lets independent Python workers construct graphs concurrently. Each cold run analyses every root under the same body reference limit.

The first eight-worker XML run reached publication after 900.29 seconds. Its 41.36 GiB sidecar contained 367 partial contexts and 13 unavailable contexts. All 13 failures were Java heap errors. With `--retry-heap-mib`, the runner waits for the regular workers to stop, then retries each heap failure once using the larger approved heap. The result records the retried roots, and the run includes retry time and memory. Other failures retain their original classification.

`CompositionJointSafetyProof` failed with 4 GiB and exported 959,288,905 bytes at 8 GiB. That export contained 66,404 instance nodes. Matching declarations against every instance took 462.22 seconds for graph construction. Grouping the candidates by span reduced that phase to 56.80 seconds in a second profile. Both profiles produced 81,496 symbols, 4,064,825 edges and 2,913 diagnostics. These single-root timings are diagnostics and use separate runs.

The complete graph exceeded SQLite’s single-string limit. Storing instances and other graph records in individual rows allowed a test insertion of the large proof to complete in 245.52 seconds. The insertion was rolled back. The current [compact schema](configuration.md#persistent-semantic-index) builds a separate index.

The 8 GiB retry still exhausted the Java heap on `CompositionJointRecipientActivationProof`. At 16 GiB, the exporter produced 1,534,617,933 bytes. The Python graph contained 125,944 symbols and 6,670,372 edges. The profile took 145.63 seconds for XML parsing, 82.88 seconds for graph construction and 365.03 seconds for the test insertion. The 16 GiB setting is a JVM heap ceiling for one retry at a time. It can exceed the provisional 4 GiB process-tree target.

We stopped the three exploratory XML runs before they completed publication or warm queries. The first two reached publication after staging 380 roots each. The second took 2,443.99 seconds including the 13 retries, with 379 partial contexts and one unavailable context. Its staging database reached 59.92 GiB. The third reached 152 roots in 420 seconds. These exploratory runs are excluded from the cold-build and warm-query measurements.

The Java helper runs SANY once, traverses the semantic graph by node identity and emits only graph records. It preserves the instantiated declarations and substitutions while skipping repeated walks of generated copies of definition bodies. On the same `CompositionJointRecipientActivationProof` root, a 1 GiB heap sufficed. The helper wrote 16,205,908 bytes of graph records. The graph contained 15,861 symbols, 122,396 edges and 3,280 diagnostics. The helper took 12.77 seconds, the reader 2.36 seconds, graph construction 3.67 seconds and the rolled-back insertion 3.94 seconds. The smaller graph reflects the different handling of generated bodies. The source oracle checks the resulting bindings.

The three full runs used commit `87ec887` throughout. To reproduce those measurements, use that revision when building the helper and running the benchmark. A follow-up check of the largest proof found 3,242 unresolved references from unnamed theorem and proof nodes, including QED steps. Those nodes have a SANY UID but no separate definition UID. Using the node UID for those bindings produced 16,407 symbols, 126,328 edges and 38 coverage diagnostics on that root, with zero unresolved references. Commit `c244ded` implements that correction. The full measurements below retain the original counts for replay.

In a separate diagnostic during the second cold run, ten calls to capture the composition workspace's 1,203 inputs took a median of 431.63 ms. The corresponding graph lookups for `CompositionFaultRetireReceive` in a single-root database took 2.61 ms median. The service includes source freshness checks in the warm workload. These diagnostic medians were taken under concurrent load.

## Task 7 measurements

The original XML measurements used the pinned JAR and TLAPS source, OpenJDK 25.0.5.1 and Python 3.15.3. The host has 20 logical CPUs and about 30.5 GiB of RAM. Suite groups ran concurrently on disjoint sets of four logical CPUs. These are host observations. The Java 17, four-core, 16 GiB reference configuration remains pending.

The [machine-readable measurements](../benchmarks/slytheros/measurements.json) include individual runs, resource peaks, diagnostics, oracle scores and incremental consumer lists. The raw local records are under `.tla-mcp-state/task7-*`. The original composition set holds the two timed-out attempts and no `summary.json`, because its third configured attempt was stopped after two consecutive timeouts. The runner changed during the measurement period. The saved manifests identify the code at launch. The later edit and probe runs used revised checks for the inventory’s expected consumers and the single-root oracle. The system navigation cases were identical across these revisions.

| Workload | Roots | Cold median and range (s) | Warm p95 by session (ms) | Peak RSS (GiB) | Database (GiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Interaction | 36 | 78.35 (77.20–78.39) | 28.0, 27.7, 27.1 | 1.09 | 0.59 |
| Communication | 161 | 666.19 (649.69–763.16) | 43.5, 35.4, 35.1 | 3.82 | 7.60 |
| Lifecycle | 55 | 126.63 (125.15–127.55) | 25.6, 21.1, 24.4 | 1.46 | 1.16 |
| Synchronization | 90 | 262.33 (255.65–277.62) | 93.6, 82.0, 92.5 | 2.27 | 1.93 |
| Faults | 15 | 11.22 (11.22–11.57) | 11.4, 12.4, 12.1 | 0.46 | 0.05 |
| Composition (Java API) | 380 | 1106.25 (1105.45–1106.92) | 303.1, 310.5, 306.0 | 4.06 | 24.72 |
| Composition (XML) | 380 | > 2400 s cap (timeout, 2 attempts) | — | 14.38–16.62 | — |
| Composition probe | 1 | 3.45 (3.15–3.52) | 160.3, 107.4, 111.1 | 0.24 | 0.04 |

The full Java API runs used OpenJDK 25.0.5.1, Python 3.12.16, eight analysis processes, a 1 GiB heap per JVM and the host's 20 logical CPUs. All 380 roots published in each run. Every context had partial coverage. Each run recorded 160,408 unresolved references, 7,520 coverage limitations and 65 missing DEF locations. All 100 timed queries passed in each session. S04 returned the three expected cross-suite references with exact locations and rejected the incorrect local binding.

The analysis and staging phase took 332.65, 322.39 and 319.46 seconds. Publication took 772.48, 781.62 and 786.15 seconds, about 71% of the median build. The composition suite alone exceeded the 600-second product target. All three warm p95 values exceeded 250 ms. Peak RSS reached 3.96, 3.85 and 4.06 GiB, exceeding the 4 GiB objective once. The database column reports the median size and the peak column reports the largest sampled peak.

The interaction workload and the composition probe matched all 17 checked graph facts, with no false positives or false negatives. The interaction definition also matched its full source excerpt. The negative check rejected the incorrect local binding. This gives 100% precision and recall for the checked edges. The broader graph contains unresolved references and incomplete spans.

The interaction median exceeded the proposed 30-second limit. The communication suite alone exceeded the proposed 600-second limit for all six suites. The full composition build (380 roots, four workers) did not complete within the proposed 2400-second cap: two independent attempts each reached the cap, with a peak process-tree RSS of 14.38 and 16.62 GiB, and the third configured attempt was stopped. The XML probe covers only its single root. Three interaction runs showed different frontend coverage. Two had XML parse errors affecting a total of three roots. The remaining run indexed all 36 with partial coverage. The first communication run also failed to parse the XML for `ChannelStoreOrderProof`, which caused 25 failed queries. The other two communication runs passed all 100 queries each. The per-run results preserve the errors and affected paths.

The two edits both matched the inventory's predicted consumers. For `ArbitrationProbe!Eligible`, the index reanalysed one root and reused 35. Refresh took 25.12 seconds and the sampled post-build peak was 635 MiB. For `Receive!Next`, the index reanalysed 33 roots and reused three. Refresh took 98.82 seconds and peak memory was 1,092 MiB. Both queries returned the updated source, and historical lookups returned the original source with a stale flag. The disposable copies were restored.
