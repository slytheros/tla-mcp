# Compatibility and limits

Linux x86-64 is the production target. The installation checks used Ubuntu 26.04.1, MCP 2.4.1, tqdm 4.70.2, OpenJDK 17.0.21.1 and tla2tools 1.7.4. The wheel declares Python 3.12 or newer. We tested the wheel on Python 3.12.16 and installed the source distribution on Python 3.15.3. macOS and Windows need separate integration evidence.

| Capability | Tested inputs | Result and limit |
| --- | --- | --- |
| Wheel and CLI | Clean virtual environment, locked runtime dependencies, launch outside the checkout | The console script loads the installed package and returns schema 1 JSON. Java, the JAR and TLAPM are external inputs. |
| MCP stdio | MCP Python SDK 2.4.1, legacy initialization | The client discovers 15 tools and reads structured responses. A sandbox that stalled the stdio handshake timed out. The Linux host passed the same tests. |
| Workspace and paths | Paths with spaces and Unicode, separate source roots, ordered libraries, relative state directory | Paths resolve under the approved workspace. An explicitly approved absolute library can be external. Workspace-relative paths cannot escape the root. |
| SANY navigation | Java 17, tla2tools 1.7.4, XML exporter and direct Java API helper | Both support the checked definitions, references and proof edges. A different graph protocol header yields unavailable coverage. |
| Module instantiation | [Reservations](../examples/reservations) with an explicit substitution and two libraries providing `Capacity` | The first library wins. The reference resolves to `Reservations!Desk!Available`. The generated declaration points to the INSTANCE site. |
| Hierarchical proofs | [Permissions](../examples/permissions) with a nested library and two proof levels | The inner QED exposes its parent, enclosing theorem and citation. Source context describes possible visibility. Actual obligation hypotheses require a matching TLAPM job. |
| TLC | Pinned JAR, local Linux worker, finite models | A successful check and an invariant violation have distinct outcomes. A finite check is evidence for its selected model and configuration. |
| TLAPM | Toolbox protocol fixtures, strict mode and capability checks | The generic adapter requires supported flags and complete obligation evidence. Missing strict mode, missing proofs and empty selections cannot establish proof success. |
| SlytherOS | Project runner, local pinned image, TLAPM v1.6.0-slytheros.2 and Temurin 17.0.21+9 | The project verifies its own evidence. The tooling and interaction controls passed. The generic adapter's fixture coverage is separate from these project runs. |
| Cancellation | Linux process groups, queued and active jobs, child processes ignoring termination | Tests cover cancellation, timeouts, repeated cancel and child cleanup. The local worker requires Linux subreaper support. |

## Tool and language boundaries

An absent or disabled toolchain allows workspace snapshots. Indexing returns unavailable coverage and jobs for the missing tool return `unavailable`. Explicit tool paths must be absolute files. The generic service fingerprints configured files and checks protocol capabilities. The benchmark additionally enforces exact digests. A different Java or JAR version needs its own compatibility checks.

The adapter reports partial coverage for missing token locations, generated declarations and unresolved references. A checked positive binding can still be exact. An empty answer from partial coverage cannot establish absence. Nested instances can lose their full instance context. The Java helper skips repeated traversal of generated definition bodies. The [frontend report](r0-trial-final-report.md) and [configuration guide](configuration.md) describe these boundaries.

The verification worker uses native paths and refuses a JAR path containing the platform's Java classpath separator. The index requires SQLite with FTS5. The project config accepts schema 1 and can only narrow approved execution limits. A changed configuration requires a server restart.

## Reproduce the installation checks

Supply a Python 3.12 interpreter, uv, Java 17 and the pinned JAR. Run from the repository root. The installation test builds the source archive and wheel, creates a clean environment, installs locked runtime dependencies and installs the wheel. It checks the import origin, executable, MCP handshake and project queries from outside the source tree.

```sh
export TLA_MCP_JAVA=/usr/bin/java
export TLA_MCP_JAR="$PWD/tools/tla2tools.jar"
export TLA_MCP_REQUIRE_TOOLCHAIN=1
uv run --locked pytest -v tests/contract/test_installation.py tests/integration/test_process.py
```

For both SANY readers, build the [graph helper](configuration.md#direct-sany-graph-helper) and set `TLA_MCP_SANY_HELPER` to its absolute path before running the full suite. The [benchmark guide](benchmark.md) gives the SlytherOS inputs.
