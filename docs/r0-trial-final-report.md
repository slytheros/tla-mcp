# R0 feasibility trial final report

Date: 23 December 2026. Decision: accept SANY XML for the validated R0 scope and retain the semantic adapter boundary. The [frontend decision](decisions/0001-semantic-frontend.md) specifies fields unavailable or deferred to later tasks.

## Trial conditions

- Bound: 90 minutes. Executed in the existing local `tla-mcp-r0-trial:latest` image `b43f59f83eb0`, with Java 17.0.21.1, Python 3.12.16, uv 0.14.0 and `-Xmx2g`. The JAR checksum matches the pinned SlytherOS 1.7.4 artifact.
- SlytherOS revision: `bcc5761c9ecbc2d6e77331b2d371c8dbe5b09465`. The 36 interaction modules were archived into a temporary directory from that Git object, leaving the external checkout intact. The oracle validates the SHA-256 of the complete sorted source manifest before analysis.
- TLAPS library: `library/TLAPS.tla` obtained from the exact upstream commit `901ae51ed5224f88d43a1a02969cd9be4ed1b48d`; SHA-256 `9afe54984062748a0568966434cc0945d682f8cd89fdbc38f73b5579751b0c55`. This source file was used for semantic resolution, without installing or running TLAPM.

## Results

| Check | Result |
| --- | --- |
| Locked integration suite | 9 passed, zero skips |
| Pinned interaction oracle | 10 explicit theorem citations, 2 DEF targets, BY ONLY marker and source positions matched |
| Locked unit suite | 82 passed, 3 skipped (optional external scratch XML files absent) |
| Ruff | All checks passed |
| TLC configuration control | Passed with the finite authored invariant |

The first review reproduced a false-green result of 1 pass and 6 skips, due to invalid fixtures and an incorrect XMLExporter invocation. The revised tests failed before repairs, including launch errors, skipped-reference assumptions and missing DEF location classification. The revised tests now fail on a configured toolchain's export errors.

## Observed coverage

- Separate declarations `A!Same` and `B!Same`, named instance symbols, the two different `Counter!MaxValue` literal substitutions, LOCAL internal calls, nested LET bindings, independent same-name binders and recursive self-reference matched hand-reviewed spans and identities.
- The negative LOCAL and nested duplicate-binder cases produce semantic errors; malformed syntax produces a parse error. The fixture config assigns its declared constants and checks its stated invariant with TLC.
- `BY`, `BY ONLY`, DEF targets, theorem and step citations, and QED are preserved. The raw XML marks `BY ONLY` with an empty `<only/>`. DEF references omit individual token spans; an explicit diagnostic and enclosing clause span preserve this distinction. Anonymous formal parameters may omit names/locations, and non-token SANY spans can cover an entire application. See the decision for the remaining classification and scope limitations.
- The interaction theorem starts at line 7 and cites AdvanceChronology, PublishChronology, MakeAvailableChronology, CaptureChronology, ReconcileChronology, OfferChronology, CancelChronology, ReuseChronology, NotifyChronology and StutterChronology. It separately expands Next and SupplyEpisode and includes the built-in fact TRUE. The oracle compares qualified target identities and citation spans.

The benchmark uses streaming body reference accounting and verifies zero dangling and zero dropped references. It is a semantic navigation trial; no project proof acceptance is claimed.

## Retained trial output

# R0 feasibility trial

Java: openjdk version "17.0.21.1" 2026-11-17
OpenJDK Runtime Environment (build 17.0.21.1+2-1-22.04.1-Ubuntu)
OpenJDK 64-Bit Server VM (build 17.0.21.1+2-1-22.04.1-Ubuntu, mixed mode, sharing)

JAR SHA-256: `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`

Exit: 0, wall time: 5.399s, maximum child RSS: 254356 KiB (Linux).

```text
============================= test session starts ==============================
platform linux -- Python 3.12.16, pytest-9.2.0, pluggy-1.7.0 -- /tmp/tla-mcp-venv/bin/python
rootdir: /workspace
configfile: pyproject.toml
plugins: anyio-4.16.0
collecting ... collected 9 items

tests/integration/test_sany_feasibility.py::test_export_preserves_bindings_and_locations PASSED [ 11%]
tests/integration/test_sany_feasibility.py::test_module_instance_substitutions PASSED [ 22%]
tests/integration/test_sany_feasibility.py::test_proof_export_coverage PASSED [ 33%]
tests/integration/test_sany_feasibility.py::test_invalid_module_diagnostics PASSED [ 44%]
tests/integration/test_sany_feasibility.py::test_no_library_paths PASSED [ 55%]
tests/integration/test_sany_feasibility.py::test_streaming_references PASSED [ 66%]
tests/integration/test_sany_feasibility.py::test_invalid_scope[InvalidLocal-LocalHelper] PASSED [ 77%]
tests/integration/test_sany_feasibility.py::test_invalid_scope[InvalidShadow-Multiply-defined symbol 'x'] PASSED [ 88%]
tests/integration/test_sany_feasibility.py::test_configuration_properties PASSED [100%]

============================== 9 passed in 3.53s ===============================

Interaction oracle
{
  "oracle": "passed",
  "theorem_sha256": "e5cfa85de164d49f2a78df0ad3949c9b6c0e4dc602cfeab164272d9ed154a82d",
  "tlaps_sha256": "9afe54984062748a0568966434cc0945d682f8cd89fdbc38f73b5579751b0c55",
  "suite_manifest_sha256": "9257fee4515ebaf0e556486094f57e6ed3ac7f131902269bd78de0b59945ee3b",
  "suite_sources": {
    "ArbitrationProbe.tla": "141525204a5de421ad3a84f1d23307d8fe2996dea49d321b6bde8675ca375ff3",
    "Receive.tla": "a9e1f6a9f6831ab326aae73cf2d7d224e73b3342c661251eafbadd7b795dc401",
    "ReceiveActionFacts.tla": "13aa7ab6b125b32ca19e9d27ff9c01b1f31fdb1f4b711daa162d898a53f08043",
    "ReceiveAuthorizationSafetyProof.tla": "1a5a3066f4298b6860ff492978e7097b07e09ca550a31118c90db3a682d8bf59",
    "ReceiveChronologyAdvanceProof.tla": "283393b527ec9b8a27a5d4e5ecfed999c6d3aaf833712279e9f9e0075211a112",
    "ReceiveChronologyCaptureProof.tla": "b38705622ef4d6943b15a2286821d4a92dad0e771b9760f02452ae4ba9a3be5d",
    "ReceiveChronologyFacts.tla": "673e98b3e973303d8e28136d6b11498942de8aac795cf23f2fad90692bef9af1",
    "ReceiveChronologyFrameProof.tla": "2db0535b4ab4f7be8c9fc62d19157a7b0d095b46c0ecd8b1d1379e361db8e997",
    "ReceiveChronologyOfferProof.tla": "fadd938e8dd7b5cf5c248dd2341c43ac2ed12ee5771387256bdcf35d94a8b0a4",
    "ReceiveChronologyProducerProof.tla": "44c1dd7fda48f2bb9d92503bde20017c6a80dcbe5262bc4d5fdaeffb4f427f64",
    "ReceiveChronologyProof.tla": "e5cfa85de164d49f2a78df0ad3949c9b6c0e4dc602cfeab164272d9ed154a82d",
    "ReceiveControlFacts.tla": "5297f24a1f3da99f25b4fa7ad6282440c56e9f7116cf83d1c54c8ad7e84ef412",
    "ReceiveCopySafetyProof.tla": "a422110977a092ac271fc530ed05f44063973b1265df4528502bb0e19cf93ac5",
    "ReceiveCountProof.tla": "189f9dd69f2c601e0ff3c5aee3b18056d6f32ba97df8f15fae3d52d84bbd143c",
    "ReceiveDataFacts.tla": "fdae8f5b3cf347763d807ecba62fc4d89bf4b90a5536f25e8c75bbb03a026cb0",
    "ReceiveDomainProof.tla": "f6bb0cfcf833318de51634848cd607b7913af82664ad79c94055ffe64dddf891",
    "ReceiveFinite.tla": "ee2c450f292774a43fb1b0f0048daa52d5b689b6f11e540c6c02921d519cd214",
    "ReceiveFrames.tla": "52d501f01e10f6834afc590013c2165ba6190815019bba1d95db9571e0518af0",
    "ReceiveGateDataProof.tla": "da0849e7f0d7f96b9e0b3f9cd99795ebd7854d74396c1d2421f5663a40493de8",
    "ReceiveGateLifetimeProof.tla": "6f7fb2d5ffed7cdf8a5ae0705b028afa2edc2610acfd22c8d490d08c15f581fe",
    "ReceiveGateProof.tla": "15855519fd28c0ed98b1a6a3a5bad84cc09caf6748ab7a0b578d157ee9366ab2",
    "ReceiveGateStateProof.tla": "b0ef5fae10c56b0701a11e3476db6c7102b212ba3d3ee08f6254af14ae224ccb",
    "ReceiveInvariant.tla": "73f135d8fc224531b2d670b9ae85ccbecca02e0ccf6a93fe2e02e1337932a7ee",
    "ReceiveProgress.tla": "6d7d221e0cc737a48abc6b18e5d13356e324ca06d50a4608291996956801f8c1",
    "ReceiveProgressFacts.tla": "067ab9e8b9ff8309c82146c8924ddf60fb2feb3a3bae8db68d46e2f187201048",
    "ReceiveProtocolProof.tla": "7b560ef4345b98cf7d85189aac8c4bd0b3870117f1bb726072817cd567fb1123",
    "ReceiveRetirementProof.tla": "189443f44c07d0292a7419a9820c6be138410bfbdd8df0bcf9c6e6e24ec9c609",
    "ReceiveSafety.tla": "9aa6ea89bc00b77bbbc9c5fdd545facd8b66941728014c24cab624f328126199",
    "ReceiveSelectionSafetyProof.tla": "7e0419f51a6f6974ded86ad846aefbc1f4e14ef81c7f7922b59e465318f94126",
    "ReceiveStageDataProof.tla": "62706e51033a3d98c94d390553efacf59a494457fef77edea917d3f838088252",
    "ReceiveStageFacts.tla": "56dca8f524e0207a4f33f80610974394dfed8e1c7f99fe7b5cbea742d964d88c",
    "ReceiveStageOfferProof.tla": "877b2efeb3be9b3d706fe79f935d6cdf0cf0487a15dad1b19cdca5f06f70513d",
    "ReceiveStageProof.tla": "6ffa83047520c5681cbd8278e5d0cf70833752e55387fcaf752986c296748336",
    "ReceiveStageReturnProof.tla": "e9fe16a646bf8edf2d1a4ed54b5f281d17cdeb66a0807a4ec1b04f5e2aae0dee",
    "TemporalEliminationProbe.tla": "dc1233e629f7f68462f70a63da816d79c57cf85122ce6bef5ecee318e8a58129",
    "TemporalProbe.tla": "9c7982929f37a70f2080b6428bb9ee85b8026bce5022e66ad9eab15209b6f230"
  },
  "java_seconds": 0.483,
  "java_peak_rss_kib": 254356,
  "python_peak_rss_kib": 30956,
  "stats": {
    "entries": 1217,
    "xml_bytes": 4052826,
    "parse_seconds": 0.304,
    "kind_counts": {
      "BuiltInKind": 29,
      "TheoremNode": 340,
      "TheoremDefNode": 284,
      "FormalParamNode": 322,
      "UserDefinedOpKind": 168,
      "ModuleNode": 12,
      "OpDeclNode": 62
    },
    "anonymous_params": 32,
    "missing_location": 0,
    "dangling_refs": 0,
    "symbols": 877,
    "references": 5981,
    "body_references": 11069,
    "body_references_inline": 0,
    "body_references_streamed": 11069,
    "body_references_dropped": 0,
    "body_dangling_references": 0,
    "instances": 0,
    "proofs": 271
  },
  "diagnostics": [
    "SANY exports DEF targets and their enclosing BY clause, but omits individual DEF occurrence locations",
    "32 FormalParamNode(s) have no location/uniquename (SANY anonymous parameters); they are identified by uid only"
  ]
}

```
