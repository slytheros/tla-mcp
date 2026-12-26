---- MODULE Reservations ----
EXTENDS Naturals
Desk == INSTANCE Capacity WITH Limit <- 4
VARIABLE booked
Init == booked = 0
Reserve == /\ Desk!Available(booked)
           /\ booked' = booked + 1
Next == Reserve \/ UNCHANGED booked
Spec == Init /\ [][Next]_booked
WithinLimit == booked \in 0..4
====
