---- MODULE InvalidShadow ----
EXTENDS Naturals
Bad(xs) == \E x \in xs : \E x \in xs : x > 0
====
