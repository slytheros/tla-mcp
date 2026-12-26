---- MODULE Permissions ----
EXTENDS Access
THEOREM RequiresGrant ==
  \A active, granted \in BOOLEAN : Allowed(active, granted) => granted
PROOF
  <1>1. ASSUME NEW active \in BOOLEAN, NEW granted \in BOOLEAN,
                Allowed(active, granted)
        PROVE granted
    <2>1. active /\ granted BY DEF Allowed
    <2>2. QED BY <2>1
  <1>2. QED BY <1>1
====
