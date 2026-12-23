----------------------------- MODULE Counter -----------------------------
EXTENDS Naturals

CONSTANT MaxValue
ASSUME MaxValueAssumption == MaxValue \in Nat

Count == 0
Increment(count) == count + 1
Decrement(count) == IF count > 0 THEN count - 1 ELSE 0

THEOREM CounterBounds == ASSUME MaxValueAssumption PROVE 
  \A c \in 0..MaxValue : Increment(Decrement(c)) <= MaxValue

=============================================================================
