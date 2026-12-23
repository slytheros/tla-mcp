# R0 feasibility trial

## Prerequisites

Use Python 3.12+, uv, Java 17, and tla2tools.jar 1.7.4. The checked-in JAR has the same SHA-256 as the SlytherOS toolchain lock. Set the adapter's actual configuration variables.

```sh
export TLA_MCP_JAVA=/path/to/java17/bin/java
export TLA_MCP_JAR="$PWD/tools/tla2tools.jar"
export TLA_MCP_STATE_DIR="$PWD/.tla-mcp-state"
export TLA_MCP_REQUIRE_TOOLCHAIN=1
uv sync --locked
uv run --locked pytest tests/integration/test_sany_feasibility.py -v
```

The configured fixture suite requires successful semantic exports, exact expected bindings and source coordinates, distinct substitutions, proof targets, BY ONLY markers, a valid TLC configuration and classified negative controls. A missing toolchain fails when `TLA_MCP_REQUIRE_TOOLCHAIN=1`; developer runs without that flag may skip only when tooling is unavailable.

## Full bounded trial

Use a disposable archive of the interaction suite from SlytherOS revision `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465`. Supply the trusted `TLAPS.tla` from upstream TLAPM commit `901ae51ed5224f88d43a1a02969cd9be4ed1b48d`, as identified by the SlytherOS toolchain lock. The adapter does not run TLAPM. The oracle checks the source and library digests before execution.

```sh
mkdir -p /tmp/r0-corpus
git -C /path/to/SlytherOS archive bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465 models/interaction \
  | tar -x -C /tmp/r0-corpus
uv run --locked python scripts/run_r0_trial.py \
  --interaction /tmp/r0-corpus/models/interaction \
  --tlaps /path/to/TLAPS.tla
```

The complete run has a 90-minute deadline and writes a report to `.r0-trial-results/`. It records fixture output, JAR identity, the pinned interaction theorem oracle, source hashes, time, and maximum RSS of the Java and Python processes. The trial does not verify proof obligations.

## Java 17 container

```sh
docker build -t tla-mcp-r0-trial:latest -f docker/Dockerfile .
docker run --rm -v "$PWD:/workspace" tla-mcp-r0-trial:latest
```

For the full run, mount the disposable corpus and separately supplied TLAPS library read-only and pass the same `uv run --locked python scripts/run_r0_trial.py` command with container paths. The container uses a separate temporary uv environment, avoiding host virtual environment changes.
