# TLA+ MCP Server Design Document

## Overview

The TLA+ MCP Server is a standalone, local-first development server that provides semantic navigation, proof discovery, and verification management for TLA+ specifications. This document describes the system architecture, design principles, and key technical decisions.

## Architecture Principles

### Clean Architecture Layers

1. **Domain Layer** (`src/tla_mcp/domain.py`)
   - Pure data types with no external dependencies
   - Semantic identity and provenance tracking
   - Immutable value objects using frozen dataclasses

2. **Application Layer** (`src/tla_mcp/workspace.py`, `index.py`, `queries.py`)
   - Business logic and policy ownership
   - Workspace management and snapshot handling
   - Index construction and query processing

3. **Adapter Layer** (`src/tla_mcp/adapters/`)
   - External tool integration (SANY, TLC, TLAPS)
   - Storage implementations (SQLite)
   - Process management and toolchain discovery

4. **Interface Layer** (`src/tla_mcp/cli.py`, `mcp_server.py`)
   - CLI commands and MCP tool endpoints
   - Input validation and result presentation
   - Shared application composition root

### Key Design Decisions

#### Semantic Identity Model

- **Symbol IDs**: Deterministic within a snapshot using `<module>!<name>` format
- **Collision handling**: Append `#<uid>` suffix when semantic IDs collide
- **Stability**: IDs are stable for identical inputs but may change across edits
- **Instance mangling**: Module instantiations use `<instance>!<symbol>` notation

#### SANY XML Integration Strategy

The system uses tla2tools 1.7.4's `XMLExporter` as the primary semantic extraction tool. The accepted R0 scope and limitations are recorded in [ADR 0001](decisions/0001-semantic-frontend.md).

- **Streaming parser**: Uses `xml.parsers.expat` to avoid retaining a DOM; memory scales with entries and retained reference tiers
- **Two-tier reference model**: 
  - Tier 1: Structural references (module symbol inventory, proofs, instances) always materialized
  - Tier 2: Body references streamed via callback or capped inline retention
- **Memory efficiency**: Multi-gigabyte exports handled without DOM overhead

#### Proof Structure Representation

- **Theorem nodes**: Root theorems with ordered proof step lists
- **Proof steps**: Individual `<n>` numbered steps with BY clause justifications  
- **QED detection**: Identified via `$Qed` builtin reference in step definitions
- **Justification tracking**: Separate handling for facts, definitions, and the BY ONLY flag

## Component Responsibilities

### Domain Types (`domain.py`)

```python
# Core semantic entities
Symbol          # Declaration with stable identity and source span
Reference       # Connection between symbols with provenance
ModuleInstance  # Module instantiation with substitutions
ProofOutline    # Theorem proof structure and steps
AnalysisResult  # Complete semantic bundle for one export
```

### Toolchain Management (`toolchain.py`)

```python
# External tool integration
Toolchain       # Java + tla2tools.jar configuration
RunOutcome      # Process execution results with classification
Status          # Outcome enumeration (OK, PARSE_ERROR, OOM, etc.)
```

### SANY Adapter (`adapters/sany.py`)

```python
# XML export processing
walk_xml()      # Streaming parser entry point
BodyRef         # Tier-2 reference streaming record
_Walker         # Expat state machine implementation
```

## Data Flow

1. **Workspace Discovery**: Identify TLA+ source files and module dependencies
2. **Toolchain Setup**: Locate Java runtime and tla2tools.jar
3. **Semantic Extraction**: Run XMLExporter and stream-parse the output
4. **Index Construction**: Build symbol tables, reference graphs, and proof outlines
5. **Query Processing**: Resolve symbols, traverse dependencies, analyze impact
6. **Result Presentation**: Format semantic information for CLI/MCP consumers

## Performance Characteristics

### Memory Usage

- **Streaming parser**: Constant memory regardless of export size
- **Reference tiering**: Body references streamed to avoid accumulation
- **Bounded retention**: Configurable caps on inline reference storage

### Scalability Targets

- **Small specs** (< 100 modules): Full in-memory analysis
- **Medium specs** (100-500 modules): Streaming with structural reference retention  
- **Large specs** (> 500 modules): Complete streaming with external storage

## Testing Strategy

### Unit Tests

- Domain type serialization and identity rules
- Toolchain discovery and command construction
- XML parsing accuracy against known fixtures
- Reference classification and proof structure extraction

### Integration Tests  

- End-to-end SANY export processing
- Memory usage validation on large specifications
- Cross-module dependency resolution
- Proof citation tracking accuracy

### Contract Tests

- CLI interface stability
- MCP tool schema compatibility
- JSON serialization round-trips
- Error handling and diagnostic reporting

## Security Considerations

### Process Isolation

- External tools run with controlled environment variables
- Working directory isolation for each analysis run
- Resource limits enforced via JVM options

### Input Validation

- Path traversal prevention in workspace configuration
- Tool argument sanitization to prevent injection
- File size and complexity limits for DoS protection

## Future Extensions

### Planned Enhancements

- **Incremental indexing**: Cache semantic analysis across edits
- **Distributed processing**: Parallel module analysis for large projects
- **Advanced proof analysis**: Lemma discovery and obligation tracking
- **IDE integration**: Real-time semantic feedback during editing

### Integration Points

- **Version control**: Change detection and impact analysis
- **CI/CD pipelines**: Automated verification in build systems
- **Documentation tools**: Semantic cross-referencing in generated docs
