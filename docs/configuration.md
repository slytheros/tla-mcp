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

The Python application API is available before the CLI or MCP interfaces are introduced.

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
