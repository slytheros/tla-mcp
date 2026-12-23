# Decision 0001 — Semantic frontend selection

**Status:** Accepted for the R0 supported scope, 23 December 2026.

Use the SANY XML exporter from tla2tools 1.7.4 and a streaming Expat decoder behind the semantic adapter boundary. Java 17 and the JAR checksum recorded in the SlytherOS toolchain lock are the reference toolchain. The decoder retains structural references and streams or explicitly caps operator-body references.

## Evidence

The [R0 trial report](../r0-trial-final-report.md) records a successful locked fixture suite and a hand-reviewed `ReceiveChronologyProof!PreserveChronology` oracle from the pinned SlytherOS interaction corpus. The exporter preserves distinct declaration and instance UIDs, binder identities in disjoint scopes, recursive references, nested LET references, proof-step citations, DEF targets and the empty `only` marker. Literal substitution values are present in `NumeralNode/IntValue`. Locations use inclusive end coordinates in XML and are converted to exclusive ends by the decoder.

## Coverage and deferred decisions

| Capability | R0 decision |
| --- | --- |
| Explicit operator, theorem and step binding | Supported for the validated fixtures and theorem. |
| Named instances and formal substitution references | Supported. Integer literals retained; a complete expression representation, default substitutions and durable instance-context identity belong to Task 2. |
| LOCAL visibility | Internal binding verified and cross-module use rejected by SANY. The XML module symbol inventory includes LOCAL definitions and carries no reliable visibility flag. External visibility enumeration is unavailable from XML alone; Task 2 must use verified source mapping or a semantic-tree helper before promising this operation. |
| Bound name shadowing | Independent same-name binder scopes resolve to separate declarations. Nested reuse of the same binder name is rejected by SANY 1.7.4; the negative fixture records that restriction. |
| Source spans | SANY declaration/application spans available. Module-name locations need workspace file mapping in Task 2. Some anonymous formal parameters have no location. |
| Explicit BY and DEF edges | Citation and expansion targets available, and BY ONLY distinguished. DEF occurrence coordinates unavailable in XML; the decoder returns the enclosing BY span separately and an explicit diagnostic. |
| Proof steps and QED | Ordered simple steps, labels and QED detection validated; full hierarchical ancestry and unnamed step context require additional validation in Tasks 2 and 6. |
| Visible hypotheses and implicit proof context | Unavailable as resolved proof edges in R0; Task 6 may derive conservative context with provenance. |
| Generated proof obligations and completion | Unavailable from SANY; Task 9 requires actual TLAPM evidence. |
| Exact operator-token location | SANY often reports the enclosing application or declaration span. Exact token positions are unavailable until verified source mapping is implemented in Task 2. |
| EXTENDS versus other imports | Module edges inferred from available symbols are heuristic. Task 2 must confirm import semantics before publishing resolved relationships. |

A Java semantic-tree exporter remains the fallback for fields where XML and validated source mapping cannot establish the required semantics. The trial establishes the core explicit binding and proof citation path, so R1 can start with XML. Any deferred operation must remain unavailable or explicitly partial until its own oracle passes. This decision does not establish proof validity or complete corpus support.
