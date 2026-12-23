---- MODULE SemanticTest ----
EXTENDS Naturals
IA == INSTANCE A
IB == INSTANCE B
C1 == INSTANCE Counter WITH MaxValue <- 5
C2 == INSTANCE Counter WITH MaxValue <- 10
MainOp == IA!Same(1) + IB!Same(2) + C1!Count + C2!Count
LOCAL LocalHelper(x) == x * 2
LocalUser(x) == LocalHelper(x) + 1
NestedLetTest(x) ==
  LET InnerOp(y) == y + 1
      OuterOp(z) == LET InnerInnerOp(w) == w * 2 IN InnerInnerOp(InnerOp(z))
  IN OuterOp(x)
ShadowTest(xs) == (\E x \in xs : x > 0) /\ (\E x \in xs : x < 10)
ASSUME A1 == 1 = 1
ASSUME A2 == 2 = 2
BaseFact == TRUE
THEOREM MainThm == BaseFact
PROOF
  <1>1. BaseFact BY DEF BaseFact
  <1>2. BaseFact BY ONLY <1>1
  <1>3. QED BY <1>2
THEOREM RootThm == BaseFact BY ONLY MainThm DEF BaseFact
RECURSIVE RecursiveSum(_)
RecursiveSum(n) == IF n = 0 THEN 0 ELSE n + RecursiveSum(n - 1)
CONSTANTS MaxVal, InitVal
VARIABLE value
Init == value = InitVal
Next == UNCHANGED value
Spec == Init /\ [][Next]_value
TypeInvariant == value \in 0..MaxVal
====
