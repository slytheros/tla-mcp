---- MODULE DefaultInstance ----
EXTENDS Naturals
CONSTANT MaxValue
Implicit == INSTANCE Counter
Explicit == INSTANCE Counter WITH MaxValue <- MaxValue + 1
Use == Implicit!Count + Explicit!Count
====
