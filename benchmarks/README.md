# R4 SlytherOS benchmark

The system workload measures navigation and invalidation on the pinned SlytherOS checkout. The project runner checks verification outcomes. The 12-session paired agent pilot is deferred, so this report has no model, token, cost or agent performance measurements.

The results below are the R4 baseline. The [semantic coverage follow-up](../docs/plans/2026-12-26-semantic-coverage.md#implementation-results) repeated all six suites and both incremental edits with the updated SANY helper. Its [machine-readable results](slytheros/coverage-results.json) include an audit of each suite's first run.

The [query coverage follow-up](../docs/plans/2026-12-26-full-context-coverage.md#implementation-and-results) used the version 3 helper and concise navigation responses. The [system results](slytheros/query-results.json) include per-case coverage checks, response sizes and both incremental edits. The [fresh project reports](slytheros/query-verification-results.json) cover the tooling and interaction controls.

## Reproduce the run

Follow the [benchmark guide](../docs/benchmark.md) to prepare a clean disposable checkout at `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465`, the pinned JAR and TLAPS source, and the direct SANY helper. Use the [frozen navigation workload](tasks/navigation.json), [source oracle](slytheros/oracle.json) and [verification cases](tasks/verification.json). The [corpus manifest](slytheros/corpus.json) fixes the input digest. The system runner checks the revision, hashes and library layout before each run.

The R4 run used Ubuntu 26.04.1 x86-64, Linux 7.0.0-56-generic, glibc 2.43, an Intel Core i7-12700H with 20 logical CPUs and 32,011,680 KiB of RAM. The environment used uv 0.13.15, Python 3.12.16, tla-mcp 0.1.0, MCP 2.4.1, tqdm 4.70.2, Ubuntu OpenJDK 17.0.21.1+2 and tla2tools 1.7.4. This host differs from the proposed four-core, 16 GiB reference machine.

The system run used eight analysis processes, a 1,024 MiB heap per JVM, a 120-second module timeout and a 2,400-second worker timeout. Each suite ran three times with a fresh database. The operating system's file cache was shared. Each session warmed all its cases once, then issued 100 timed queries in fixed order. Setup, worker startup and transport are outside the query timings. The runs shared the host with the formal controls and regression tests. Peak RSS is the maximum sum of process group RSS sampled every 50 ms. Shared pages may be counted more than once.

## System results

All 18 runs indexed their configured roots and passed all 1,800 timed queries. The [machine-readable results](slytheros/system-results.json) retain the per-run times, coverage, scores, hashes and retry history. The median product build was **581.35 seconds**. The three sums of suite build times were 581.35, 608.23 and 571.83 seconds. The second exceeded the provisional 600-second limit. These sums exclude setup, warm queries and the incremental runs.

| Suite | Roots | Cold median and range (s) | Warm p95 by session (ms) | Peak RSS (GiB) | Median database (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Interaction | 36 | 9.54 (9.48–9.73) | 21.0, 21.0, 21.0 | 1.77 | 43.1 |
| Composition | 380 | 444.25 (432.67–469.78) | 356.4, 345.8, 346.2 | 4.99 | 2,734.7 |
| Communication | 161 | 85.96 (84.37–86.36) | 82.7, 83.2, 83.4 | 4.33 | 543.2 |
| Lifecycle | 55 | 17.67 (17.59–18.05) | 37.7, 37.5, 38.6 | 2.17 | 95.0 |
| Synchronization | 90 | 23.77 (23.25–23.98) | 100.0, 99.9, 100.2 | 1.88 | 125.3 |
| Faults | 15 | 1.65 (1.65–1.67) | 18.9, 19.0, 18.8 | 0.87 | 4.6 |

Interaction met the 30-second target. Composition exceeded the 250 ms warm p95 target in every session. Composition and communication exceeded the 4 GiB peak RSS target in every run. The other suites met both limits. The database column includes SQLite sidecars present when each build returned.

The S01–S04 oracle matched the full theorem excerpt and all 17 checked graph facts per round. Precision and recall were 100% for those facts. The forbidden local binding was absent. The remaining four suites each checked four module definitions. All 737 contexts per round had partial coverage. There were no unavailable roots, frontend errors or unresolved-reference diagnostics. Each round recorded 8,003 coverage limitations and 148 unavailable DEF locations. The exact matches apply to the checked facts.

## Incremental changes

Both initial S05 workers stopped after the baseline build. The benchmark read `id` instead of `job_id` when polling a SANY job. The failure records preserve the exception and baseline measurements. After correcting the lookup, both retries used fresh disposable copies and the same toolchain. The report records both versions of the runner. The 18 suite measurements came from the original run.

| Edit | Reanalysed | Reused | Refresh (s) | Post-build peak RSS (MiB) |
| --- | ---: | ---: | ---: | ---: |
| `ArbitrationProbe!Eligible` | 1 | 35 | 7.35 | 330.0 |
| `Receive!Next` | 33 | 3 | 27.38 | 695.5 |

Both consumer sets matched the inventory and the indexed inputs. Each refreshed query returned the edited declaration. The previous snapshot returned the original statement with a stale flag. In both runs the same passing SANY evidence changed from current to stale. The runner restored the original bytes. The post-build memory sample includes the evidence job and refresh. The refresh timer covers only the index update.

The [benchmark guide](../docs/benchmark.md) reproduces the workload with the corrected runner. To regenerate this report from the retained original and retry directories, run from the repository root.

```sh
uv run --locked python -m benchmarks.report .tla-mcp-state/task11-full \
  --retry .tla-mcp-state/task11-edits > system-results.json
```

## Project verification

SlytherOS accepted the unscoped tooling and interaction reports. All 46 tooling and 73 interaction controls passed. The project runner verified the reports against current sources, toolchain identity and retained artifacts. The [verification results](slytheros/verification-results.json) include the report hashes, policy and per-case timings. The project used Python 3.15.3, Temurin 17.0.21+9, TLAPM v1.6.0-slytheros.2 and the locally built image identified by the runner.

| Case | Selection | Expected and observed outcome | Process exit |
| --- | --- | --- | ---: |
| V01 | model-positive | Counter.cfg satisfied TypeOK | 0 |
| V02 | model-false | FalseInvariant.cfg violated AlwaysZero when value changed from 0 to 1 | 12 |
| V03 | proof-positive | Proof completed | 0 |
| V04 | proof-false | False obligation failed | 10 |
| V05 | proof-omitted | Omitted proof detected | 11 |
| V05 | proof-missing | Missing proof detected | 11 |
| V06 | prove-empty-selection | No obligations selected | 12 |
| V07 | prove-receivechronologyproof | Proof completed | 0 |
| V07 | model-receivebeforecutoff | TLC completed with 205,274 distinct states | 0 |

The negative controls passed because the observed failures matched the inventory. A separate seven-case scoped report passed its checks and the project rejected it for acceptance. The two accepted reports cover their own suites. The other product suites were measured for navigation.

## Installation and portability

The [compatibility matrix](../docs/compatibility.md) records the tested capabilities. The clean Python 3.12 wheel and Python 3.15.3 source installation both exposed 15 MCP tools. The host regression suite passed 325 tests. Three optional tests lacked the external scratch XML exports `/tmp/f3.xml` and `/tmp/rt3/cjf.xml`. Ruff passed. The sandbox timed out during MCP initialization and stopped a detached CLI worker when its parent exited. The host tests exercised stdio and job cancellation with normal Linux process handling.
