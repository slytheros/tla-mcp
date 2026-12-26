# Navigation benchmark

Task 7 measures the existing index and query service against a fixed SlytherOS revision. The system workload runs locally with SANY. The paired agent pilot requires a separate execution budget.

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
  --workers 4 --run-timeout 2400 \
  --output .tla-mcp-state/benchmark-1
```

The output path must be new and outside the corpus. The outer timeout applies to each worker, including setup and queries. A failed run remains in the summary with its process time and sampled peak memory. Use a disk with space for the SQLite database and write-ahead log. A full composition run can require several GiB. Use `--suites interaction composition` for the two initial workloads, or `--incremental-only` for the two edits. Use `--composition-probe` to measure the S04 root separately with its imported libraries. The probe covers one root out of 380. Each selected suite runs three times by default. A single run with `--runs 1` is useful for a smoke test.

The pinned [corpus specification](../benchmarks/slytheros/corpus.json) fixes the revision, input digest and TLAPS digest. The runner reads the JAR digest from the checkout's toolchain lock. It checks Git status, the input set and all tracked hashes under `models/`, plus the toolchain lock and formal runner. Each run stages a verified copy of TLAPS. No project script is executed.

The input manifest covers 860 TLA+ modules and 579 configurations. The six product suites contain 737 roots. Tooling has 32 control roots and can be selected explicitly. The 91 experimental modules have no suite inventory and are recorded separately. Expected failures in the control inventories belong to verification runs. Navigation measures whether SANY can index the source.

Each suite gets its own database. Root modules resolve first in their own directory. The adapter follows the inventory's authored imports, sorts the required external suites as the project runner does, and appends the staged library. Composition uses communication, lifecycle and synchronization. Faults is declared as a dependency but has no reachable import in this revision.

## Results and replay

- `manifest.json` contains sorted paths and hashes, per-suite roots and search order, negative controls, tool identities, workload and implementation hashes, platform and CPU affinity.
- Each `*.request.json` records the run parameters. The matching `*.json` retains process status, elapsed time, memory, coverage, query answers and scores. The worker's response and log remain available for diagnosis. A timeout preserves any finished build. Each run starts with an empty index directory, which the supervisor removes after saving the results.
- `summary.json` reports build medians and ranges, per-session p95 and the incremental measurements. Replay with the same revision, library, tool hashes, workload and worker settings, using a fresh output directory. Runtime snapshot IDs include absolute paths, so compare input digests and qualified source facts across directories.

Build time includes index refresh and the published workspace status check. Setup and worker startup are outside this interval. A cold run resets the index cache. The operating system's file cache is shared. The Linux supervisor samples summed resident memory for the isolated process group every 50 ms, including Java subprocesses. This is a sampled peak. Shared pages may count more than once. Database size includes SQLite sidecars present when the build returns.

The [navigation workload](../benchmarks/tasks/navigation.json) fixes the cases and their order. Each worker warms each case once and cycles through the list for 100 timed service calls. The reported p95 is the 95th ordered sample. Timings include source freshness checks and exclude MCP transport. The other four product suites currently exercise module definitions. The interaction and composition workloads also test proof and operator edges. These repetitions measure latency on this specific query mix.

The [oracle](../benchmarks/slytheros/oracle.json) fixes expected answers from the pinned source. S01 checks the full theorem excerpt. S02 checks ten direct citations and two DEF expansions separately, including exact token spans. S03 checks both reverse citations. S04 checks three cross-suite references and forbids a local binding for the imported operator. Scores use sets so repeated answers cannot inflate precision or recall. An exact match on a checked binding can coexist with partial context coverage. An empty result after filtering a partial graph cannot establish absence. Graph queries with missing or ambiguous selectors also fail the check. The run fails on unavailable roots, frontend errors, stale inputs, invalid answers or truncated pages.

S05 applies each edit in a separate disposable copy. It compares the analysed roots with the frozen inventory closure and the previous index's recorded consumers. It checks the edited declaration, the historical declaration and the stale flag, then restores the bytes. This tests snapshot freshness. Verification evidence freshness requires the Task 10 evidence store.

## Paired pilot

```sh
uv run --locked python -m benchmarks.pilot
uv run --locked python -m benchmarks.pilot --sessions /path/to/sessions.json > pilot-results.json
```

The first command prints the [six tasks](../benchmarks/tasks/pilot.json), their fixed condition order and the hashes for the task file and oracle. The second scores locally collected sessions. The pilot has no approved execution budget. No agent sessions have run.

Before collecting results, freeze the model, reasoning level, harness, tool permissions, toolchain and equal per-session limits. Supply each session a fresh disposable workspace. Use identical repository tools in both conditions and add the server in B. Keep the oracle outside the agent workspace. Time index warm-up separately. The six tasks cover location, lemma discovery, direct dependencies, reverse impact, proof context and verification-result diagnosis.

Session input is a JSON object with `pilot_id`, `revision`, `pilot_sha256`, `oracle_sha256`, `model`, `reasoning`, `harness`, `permissions`, `toolchain`, `budget_approval`, `session_budget` and `sessions`. The budget has positive `seconds`, `tokens` and `cost` limits. Use the same currency for all sessions.

Each entry in `sessions` supplies `case_id`, `condition`, `session_id`, `workspace_id`, `status`, `facts`, `warmup_seconds`, `elapsed_seconds`, `cost`, `input_tokens`, `output_tokens` and `tool_calls`. Use null for an unavailable token count. Preserve the observed answers and failure details. The accepted statuses are `ok`, `timeout`, `error`, `cancelled` and `budget_exceeded`.

Completion rates count every session. Median reductions use only successful A/B pairs for the same task and pilot. Each reduction is `1 - B/A`. The report shows excluded pairs, missing token counts, per-pair results and recorded token totals including failed sessions. A partial schedule remains marked incomplete.

## Measurements

The host measurements used the pinned JAR and TLAPS source, OpenJDK 25.0.5.1 and Python 3.15.3. The host has 20 logical CPUs and about 30.5 GiB of RAM. Suite groups ran concurrently on disjoint sets of four logical CPUs. These are host observations. The Java 17, four-core, 16 GiB reference configuration remains pending.

The [machine-readable measurements](../benchmarks/slytheros/measurements.json) include individual runs, resource peaks, diagnostics, oracle scores and incremental consumer lists. The raw local records are under `.tla-mcp-state/task7-*`. The composition set holds the two timed-out attempts and no `summary.json`, because its third configured attempt was stopped after two consecutive timeouts. The runner changed during the measurement period. The saved manifests identify the code at launch. The later edit and probe runs used revised checks. The later runner checks the inventory's expected consumer lists and includes a single-root probe. The system navigation cases were identical across these revisions.

| Workload | Roots | Cold median and range (s) | Warm p95 by session (ms) | Peak RSS (GiB) | Database (GiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Interaction | 36 | 78.35 (77.20–78.39) | 28.0, 27.7, 27.1 | 1.09 | 0.59 |
| Communication | 161 | 666.19 (649.69–763.16) | 43.5, 35.4, 35.1 | 3.82 | 7.60 |
| Lifecycle | 55 | 126.63 (125.15–127.55) | 25.6, 21.1, 24.4 | 1.46 | 1.16 |
| Synchronization | 90 | 262.33 (255.65–277.62) | 93.6, 82.0, 92.5 | 2.27 | 1.93 |
| Faults | 15 | 11.22 (11.22–11.57) | 11.4, 12.4, 12.1 | 0.46 | 0.05 |
| Composition (full) | 380 | > 2400 s cap (timeout, 2 attempts) | — | 14.38–16.62 | — |
| Composition probe | 1 | 3.45 (3.15–3.52) | 160.3, 107.4, 111.1 | 0.24 | 0.04 |

The interaction workload and the composition probe matched all 17 checked graph facts, with no false positives or false negatives. The interaction definition also matched its full source excerpt. The negative check rejected the incorrect local binding. This gives 100% precision and recall for the checked edges. The broader graph contains unresolved references and incomplete spans.

The interaction median exceeded the proposed 30-second limit. The communication suite alone exceeded the proposed 600-second limit for all six suites. The full composition build (380 roots, four workers) did not complete within the proposed 2400-second cap: two independent attempts each reached the cap, with a peak process-tree RSS of 14.38 and 16.62 GiB, and the third configured attempt was stopped. The full suite has no completed build, database size or warm latency measurement. The probe covers only its single root. Three interaction runs showed different frontend coverage. Two had XML parse errors affecting a total of three roots. The remaining run indexed all 36 with partial coverage. The first communication run also failed to parse the XML for `ChannelStoreOrderProof`, which caused 25 failed queries. The other two communication runs passed all 100 queries each. The per-run results preserve the errors and affected paths.

The two edits both matched the inventory's predicted consumers. For `ArbitrationProbe!Eligible`, the index reanalysed one root and reused 35. Refresh took 25.12 seconds and the sampled post-build peak was 635 MiB. For `Receive!Next`, the index reanalysed 33 roots and reused three. Refresh took 98.82 seconds and peak memory was 1,092 MiB. Both queries returned the updated source, and historical lookups returned the original source with a stale flag. The disposable copies were restored.
