----------------------------- MODULE E -----------------------------
EXTENDS Naturals
ASSUME A == 1 = 1
Base == 1 = 1
THEOREM Thm == ASSUME A PROVE Base
PROOF
<1>1. Base BY DEF Base
<1>2. A
<1>3. Base BY ONLY <1>1,<1>2
<1>4. QED
=============================================================================
