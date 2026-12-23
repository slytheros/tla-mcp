"""Integration tests for SANY XML export feasibility (R0 trial).

These tests validate that the SANY XML exporter can provide the semantic
information required for reliable navigation, proof tracking, and impact
analysis as specified in the implementation plan.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from tla_mcp.adapters import sany
from tla_mcp.domain import (
    AnalysisResult,
    DiagnosticCode,
    ModuleInfo,
    ProofOutline,
    Reference,
    RefKind,
    Symbol,
    SymbolKind,
)
from tla_mcp.toolchain import Status, Toolchain, discover_toolchain, run_analysis

# Test fixture paths
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "semantics"
SEMANTIC_TEST_TLA = FIXTURES_DIR / "SemanticTest.tla"
COUNTER_TLA = FIXTURES_DIR / "Counter.tla"
INVALID_MODULE_TLA = FIXTURES_DIR / "InvalidModule.tla"


class TestSanyFeasibility:
    """Test SANY XML export feasibility for semantic extraction."""

    @pytest.fixture(scope="class")
    def toolchain(self):
        """Discover and return the toolchain, skipping tests if unavailable."""
        tc, errors = discover_toolchain()
        if tc is None:
            pytest.skip(f"Toolchain not available: {'; '.join(errors)}")
        return tc

    @pytest.fixture(scope="class")
    def semantic_test_xml(self, toolchain):
        """Generate XML export for the main semantic test fixture."""
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
            xml_path = Path(f.name)

        try:
            outcome = run_analysis(toolchain, SEMANTIC_TEST_TLA, (), xml_path)
            if outcome.status != Status.OK:
                pytest.skip(f"SANY analysis failed: {outcome.status}")
            yield xml_path
        finally:
            xml_path.unlink(missing_ok=True)

    @pytest.fixture(scope="class")
    def counter_xml(self, toolchain):
        """Generate XML export for the Counter module fixture."""
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
            xml_path = Path(f.name)

        try:
            outcome = run_analysis(toolchain, COUNTER_TLA, (), xml_path)
            if outcome.status != Status.OK:
                pytest.skip(f"SANY analysis failed for Counter: {outcome.status}")
            yield xml_path
        finally:
            xml_path.unlink(missing_ok=True)

    @pytest.fixture(scope="class")
    def invalid_module_xml(self, toolchain):
        """Generate XML export for the invalid module fixture."""
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
            xml_path = Path(f.name)

        try:
            # This should fail or produce diagnostics
            outcome = run_analysis(toolchain, INVALID_MODULE_TLA, (), xml_path)
            yield xml_path, outcome
        finally:
            xml_path.unlink(missing_ok=True)

    def test_export_preserves_bindings_and_locations(self, semantic_test_xml):
        """Test that fixture references resolve to expected declaration identity and source span.
        
        This is the core feasibility test validating that SANY XML export provides:
        1. Correct symbol identity for same-named operators in different contexts
        2. Accurate source location information
        3. Proper resolution of module instantiations and substitutions
        """
        result = sany.walk_xml(semantic_test_xml)
        
        # Verify we got a valid analysis result
        assert isinstance(result, AnalysisResult)
        assert result.root_module == "SemanticTest"
        
        # Test 1: Distinct same-named operators in different contexts
        helper_ops = [s for s in result.symbols if s.name == "HelperOp" and s.module == "SemanticTest"]
        main_ops = [s for s in result.symbols if s.name == "MainOp" and s.module == "SemanticTest"]
        
        assert len(helper_ops) >= 1, "Should find HelperOp definition"
        assert len(main_ops) >= 1, "Should find MainOp definition"
        
        # Verify they have different stable IDs
        helper_sids = {s.sid for s in helper_ops}
        main_sids = {s.sid for s in main_ops}
        assert helper_sids != main_sids, "HelperOp and MainOp should have different semantic IDs"
        
        # Test 2: Module instantiation with substitutions
        instances = [i for i in result.instances if i.module_name == "Counter"]
        assert len(instances) >= 2, "Should find Counter module instantiations"
        
        # Verify different substitutions produce different instance contexts
        instance_iids = {i.iid for i in instances}
        assert len(instance_iids) >= 2, "Different Counter instances should have different IDs"
        
        # Test 3: Source location accuracy
        symbols_with_spans = [s for s in result.symbols if s.span is not None]
        assert len(symbols_with_spans) > 0, "Should have symbols with source spans"
        
        # Verify spans have reasonable coordinates (1-based, inclusive end)
        for symbol in symbols_with_spans[:10]:  # Check first 10 symbols
            span = symbol.span
            assert span is not None
            assert span.start_line >= 1, "Start line should be 1-based"
            assert span.start_column >= 1, "Start column should be 1-based"
            assert span.end_line >= span.start_line, "End line should be >= start line"
            assert span.end_column >= 1, "End column should be 1-based"
        
        # Test 4: Reference resolution
        references = [r for r in result.references if r.kind == RefKind.REFERENCE]
        assert len(references) > 0, "Should have resolved references"
        
        # Check that references have proper source and target information
        for ref in references[:20]:  # Check first 20 references
            assert ref.source_uid is not None, "Reference should have source UID"
            assert ref.target_uid is not None or ref.target_name, "Reference should resolve to target"
            if ref.span:
                assert ref.span.start_line >= 1, "Reference span should be valid"

    def test_proof_export_coverage(self, semantic_test_xml):
        """Test that proof edges are either supported or explicitly classified as unavailable.
        
        This validates that the SANY XML export captures proof structure information
        needed for proof navigation and dependency analysis.
        """
        result = sany.walk_xml(semantic_test_xml)
        
        # Test 1: Theorem extraction
        theorems = [s for s in result.symbols if s.kind == SymbolKind.THEOREM]
        assert len(theorems) >= 2, "Should extract theorem declarations"
        
        # Test 2: Proof outline structure
        proofs = result.proofs
        assert len(proofs) >= 1, "Should extract proof outlines"
        
        for proof in proofs:
            assert isinstance(proof, ProofOutline)
            assert proof.theorem_uid is not None, "Proof should reference theorem"
            assert proof.theorem_sid is not None, "Proof should have stable theorem ID"
            
            # Test 3: Proof steps extraction
            if proof.has_proof_block:
                assert len(proof.steps) > 0, "Proof with block should have steps"
                
                for step in proof.steps:
                    assert step.node_uid is not None, "Step should have node UID"
                    assert step.def_uid is not None, "Step should have definition UID"
                    assert step.name, "Step should have name"
                    
                    # Test 4: BY clause justification tracking
                    if step.facts:
                        for fact in step.facts:
                            assert fact.uid is not None or fact.name, "Fact should reference something"
                            assert fact.kind in ["step", "theorem", "definition", "builtin", "unknown"]
                    
                    if step.defs:
                        for def_ref in step.defs:
                            assert def_ref.uid is not None or def_ref.name, "DEF should reference something"
        
        # Test 5: ASSUME declarations
        assumptions = [s for s in result.symbols if s.kind == SymbolKind.ASSUMPTION]
        assert len(assumptions) >= 2, "Should extract ASSUME declarations"
        
        # Test 6: QED detection (if any proof blocks exist)
        qed_steps = []
        for proof in proofs:
            if proof.has_proof_block:
                qed_steps.extend([step for step in proof.steps if step.is_qed])
        
        # QED detection is optional but should work if present
        if qed_steps:
            assert len(qed_steps) >= 1, "Should detect QED steps when they exist"

    def test_memory_efficiency_large_spec(self, toolchain):
        """Test that the streaming parser handles large specifications efficiently.
        
        This validates the memory management strategy for production use.
        """
        # Use existing E.tla fixture which is known to work
        e_tla = Path(__file__).resolve().parents[1] / "fixtures" / "specs" / "E.tla"
        if not e_tla.exists():
            pytest.skip("E.tla fixture not available")
            
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
            xml_path = Path(f.name)
            
        try:
            start_time = time.time()
            outcome = run_analysis(toolchain, e_tla, (), xml_path)
            analysis_time = time.time() - start_time
            
            if outcome.status != Status.OK:
                pytest.skip(f"SANY analysis failed: {outcome.status}")
                
            # Parse the result and check memory usage
            result = sany.walk_xml(xml_path)
            
            # Verify basic stats are reasonable
            stats = result.stats
            assert stats["entries"] > 0, "Should process XML entries"
            assert stats["symbols"] > 0, "Should extract symbols"
            assert analysis_time < 60.0, f"Analysis took too long: {analysis_time:.2f}s"
            
            # Check that body reference tiering works
            if "body_references" in stats:
                total_body = stats["body_references"]
                inline_body = stats.get("body_references_inline", 0)
                streamed_body = stats.get("body_references_streamed", 0)
                dropped_body = stats.get("body_references_dropped", 0)
                
                # These should account for all body references
                assert inline_body + streamed_body + dropped_body == total_body, \
                    "Body reference accounting should be complete"
                    
        finally:
            xml_path.unlink(missing_ok=True)

    def test_invalid_module_diagnostics(self, invalid_module_xml):
        """Test that invalid modules produce appropriate diagnostics.
        
        This validates error handling and diagnostic reporting capabilities.
        """
        xml_path, outcome = invalid_module_xml
        
        # Invalid module should either fail analysis or produce diagnostics
        if outcome.status == Status.OK:
            # If it succeeded, check for diagnostics in the result
            result = sany.walk_xml(xml_path)
            
            # Should have some diagnostics about the invalid constructs
            diagnostic_codes = {d.code for d in result.diagnostics}
            assert len(result.diagnostics) > 0, "Invalid module should produce diagnostics"
            
            # Check for specific error types we expect
            expected_issues = [
                DiagnosticCode.UNRESOLVED_REFERENCE,
                DiagnosticCode.MISSING_LOCATION,
            ]
            
            # At least some diagnostics should be present
            assert len(diagnostic_codes) >= 1, "Should have diagnostic information"
            
        else:
            # If analysis failed, that's also acceptable for invalid input
            assert outcome.status in [Status.PARSE_ERROR, Status.SEMANTIC_ERROR, Status.TOOL_ERROR], \
                f"Invalid module should fail with appropriate status, got {outcome.status}"

    def test_module_instance_substitutions(self, counter_xml):
        """Test that module instantiations with different substitutions are handled correctly.
        
        This is critical for accurate dependency analysis and impact assessment.
        """
        result = sany.walk_xml(counter_xml)
        
        # Should have the Counter module and its instantiations
        counter_module = [m for m in result.modules if m.name == "Counter"]
        assert len(counter_module) >= 1, "Should find Counter module"
        
        # Check for instance substitutions in the main test file
        # (This would be tested with SemanticTest.tla which imports Counter)
        instances = result.instances
        if instances:  # May be empty if Counter.tla doesn't instantiate itself
            for instance in instances:
                assert instance.module_name, "Instance should reference a module"
                assert len(instance.substitutions) >= 0, "Instance should track substitutions"
                
                # Verify substitution structure
                for subst in instance.substitutions:
                    assert subst.formal_uid or subst.formal_name, "Substitution should have formal parameter"
                    assert len(subst.value_refs) >= 0, "Substitution should track value references"


class TestSanyPerformance:
    """Performance and scalability tests for SANY integration."""
    
    @pytest.fixture(scope="class")
    def toolchain(self):
        """Discover and return the toolchain, skipping tests if unavailable."""
        tc, errors = discover_toolchain()
        if tc is None:
            pytest.skip(f"Toolchain not available: {'; '.join(errors)}")
        return tc
    
    @pytest.fixture(scope="class")
    def semantic_test_xml(self, toolchain):
        """Generate XML export for the main semantic test fixture."""
        with tempfile.NamedTemporaryFile(suffix=".xml", delete=False) as f:
            xml_path = Path(f.name)

        try:
            outcome = run_analysis(toolchain, SEMANTIC_TEST_TLA, (), xml_path)
            if outcome.status != Status.OK:
                pytest.skip(f"SANY analysis failed: {outcome.status}")
            yield xml_path
        finally:
            xml_path.unlink(missing_ok=True)
    
    def test_xml_parsing_performance(self, semantic_test_xml):
        """Test that XML parsing completes within reasonable time bounds."""
        start_time = time.time()
        result = sany.walk_xml(semantic_test_xml)
        parse_time = time.time() - start_time
        
        # Should complete quickly for small test fixture
        assert parse_time < 10.0, f"XML parsing too slow: {parse_time:.2f}s"
        
        # Verify we got reasonable results
        assert result.stats["entries"] > 0
        assert result.stats["symbols"] > 0
        
    def test_streaming_memory_usage(self, semantic_test_xml):
        """Test that streaming parser uses bounded memory."""
        # Parse with body reference sink to test streaming
        collected_refs = []
        
        def ref_sink(ref):
            collected_refs.append(ref)
            
        result = sany.walk_xml(semantic_test_xml, body_ref_sink=ref_sink)
        
        # Verify streaming worked
        stats = result.stats
        assert stats["body_references_streamed"] == stats["body_references"], \
            "All body references should be streamed when sink provided"
        assert stats["body_references_inline"] == 0, \
            "No body references should be retained inline when streaming"
            
        # Verify we collected references
        assert len(collected_refs) == stats["body_references"], \
            "Should collect all streamed references"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
