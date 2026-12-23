----------------------------- MODULE F -----------------------------
EXTENDS Naturals
ASSUME A == 1 = 1
ASSUME B == 2 = 2
Base == 1 = 1
THEOREM Thm == ASSUME A PROVE Base
PROOF
<1>1. Base BY DEF Base
<1>2. A
<1>3. Base BY <1>1
<1>4. Base BY ONLY <1>2
<1>5. QED
=============================================================================
