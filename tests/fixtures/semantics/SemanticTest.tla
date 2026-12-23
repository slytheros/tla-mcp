----------------------------- MODULE SemanticTest -----------------------------
EXTENDS Naturals, FiniteSets

(* Test 1: Distinct same-named operators in different contexts *)
HelperOp(x) == x + 1
MainOp(x) == HelperOp(x) * 2

(* Test 2: Module instantiation with different substitutions *)
CounterModule(n) == INSTANCE Counter WITH MaxValue <- n
C1 == CounterModule(5)
C2 == CounterModule(10)

(* Test 3: LOCAL visibility *)
LOCAL LocalHelper(x) == x * 2
LocalUser(x) == LocalHelper(x) + 1

(* Test 4: Nested LET expressions *)
NestedLetTest(x) ==
  LET
    InnerOp(y) == y + 1
    OuterOp(z) == 
      LET InnerInnerOp(w) == w * 2
      IN InnerInnerOp(InnerOp(z))
  IN OuterOp(x)

(* Test 5: Bound name shadowing *)
ShadowTest(set) ==
  \E x \in set : \E x \in set : x > 0

(* Test 6: Proof labels and BY ONLY/DEF references *)
ASSUME A1 == 1 = 1
ASSUME A2 == 2 = 2
BaseFact == 3 = 3

THEOREM MainThm == ASSUME A1 PROVE BaseFact
PROOF
  <1>1. BaseFact BY DEF BaseFact
  <1>2. A1
  <1>3. BaseFact BY ONLY <1>1,<1>2
  <1>4. QED

(* Test 7: Recursive operator *)
RecursiveSum(n) == 
  IF n = 0 THEN 0 ELSE n + RecursiveSum(n - 1)

(* Test 8: Configuration with constant substitutions *)
CONSTANTS MaxVal, InitVal
ASSUME MaxConsistency == MaxVal >= InitVal

THEOREM ConfigThm == ASSUME MaxConsistency PROVE InitVal <= MaxVal
PROOF
  <1>1. QED BY DEF MaxConsistency

=============================================================================\ No newline at end of file
