# Decision 0001: Semantic Frontend Selection

## Status

Proposed - Pending R0 Feasibility Trial Results

## Context

The TLA+ MCP Server requires reliable semantic extraction from TLA+ specifications to provide accurate symbol navigation, dependency analysis, and proof tracking. Several approaches were considered for extracting semantic information:

### Option 1: SANY XML Exporter (tla2tools 1.7.4)

**Pros:**
- Official TLA+ toolchain component with comprehensive semantic analysis
- Well-defined XML output format with source location information
- Handles module instantiation, proof structures, and complex scoping rules
- Active maintenance and community support

**Cons:**
- Large XML exports can be memory-intensive for complex specifications
- Requires Java runtime dependency
- XML parsing adds processing overhead

### Option 2: Custom Java SANY Tree Exporter

**Pros:**
- Direct access to SANY's internal semantic tree structures
- Potential for more efficient data transfer formats
- Ability to extract information not exposed in XML export

**Cons:**
- Requires maintaining custom Java code against SANY internals
- Higher development and maintenance burden
- Risk of breaking with TLA+ toolchain updates
- More complex deployment and distribution

### Option 3: Alternative Parsers (tlc, tlapm directly)

**Pros:**
- May provide specialized information for specific use cases
- Potential integration with existing verification workflows

**Cons:**
- Limited semantic information compared to SANY
- Different output formats and capabilities
- Less comprehensive module and symbol analysis

## Decision

**Selected Approach: SANY XML Exporter (Option 1)**

We will use tla2tools 1.7.4's `XMLExporter` as the primary semantic extraction frontend, with a streaming parser implementation to manage memory usage.

### Rationale

1. **Comprehensive Semantic Coverage**: SANY provides complete module analysis including instantiation, scoping, and proof structures that are essential for our navigation and impact analysis features.

2. **Proven Reliability**: The XML export format is well-established and used by other TLA+ tools in the ecosystem.

3. **Manageable Complexity**: While XML exports can be large, our streaming parser architecture (using `xml.parsers.expat`) addresses memory concerns effectively.

4. **Maintenance Burden**: Avoids the ongoing cost of maintaining custom Java code against SANY internals.

5. **R0 Validation Path**: The feasibility trial will validate this approach against representative fixtures before committing to full implementation.

## Implementation Strategy

### Streaming Parser Design

```python
# Two-tier reference model to control memory usage
- Tier 1: Structural references (exports, proofs, instances) always retained
- Tier 2: Body references streamed via callback or capped inline retention
```

### Memory Management

- **Constant memory parsing**: Expat parser never builds full DOM tree
- **Reference tiering**: Distinguish structural vs. body references
- **Configurable limits**: Cap on inline body reference retention
- **Streaming fallback**: Callback mechanism for large exports

### Error Handling

- **Graceful degradation**: Partial analysis with explicit diagnostics
- **Tool failure classification**: Distinguish parse errors, OOM, timeouts
- **Diagnostic hints**: Actionable guidance for common failure modes

## Validation Criteria (R0 Trial)

The feasibility trial will validate:

1. **Symbol Identity Preservation**: Same-named operators in different modules resolve correctly
2. **Instance Substitution Accuracy**: Module instantiations with different substitutions produce distinct symbols
3. **Proof Structure Extraction**: Theorem citations, proof steps, and BY clause justifications are captured
4. **Source Location Fidelity**: Spans accurately reflect source positions
5. **Memory Efficiency**: Large specifications process within acceptable memory bounds
6. **Performance Characteristics**: Analysis completes within reasonable time limits

## Risks and Mitigations

### Risk: Memory Usage on Large Specifications

**Mitigation**: Streaming parser with reference tiering and configurable retention limits

### Risk: XML Format Changes in Future tla2tools Versions  

**Mitigation**: Version pinning to 1.7.4, with adapter layer isolation for future migration

### Risk: Missing Semantic Information Not Exposed in XML

**Mitigation**: R0 trial will identify gaps; custom Java exporter remains fallback option

## Consequences

### Positive

- Reliable semantic extraction using proven toolchain component
- Manageable development and maintenance complexity  
- Clear validation path through R0 feasibility trial
- Good foundation for future enhancements

### Negative

- Java runtime dependency required
- Potential memory pressure on very large specifications
- Limited to semantic information exposed in XML format

## Next Steps

1. Complete R0 feasibility trial with representative fixtures
2. Validate memory and performance characteristics
3. Document any limitations or gaps discovered
4. Proceed to R1 implementation if trial succeeds
5. Re-evaluate if trial reveals critical issues

## References

- [TLA+ Tools Documentation](https://github.com/tlaplus/tlaplus)
- [SANY Semantic Analyzer](https://github.com/tlaplus/tlaplus/tree/master/tla2sany)
- [XML Export Format Specification](https://github.com/tlaplus/tlaplus/blob/master/tla2sany/xml/README.md)
