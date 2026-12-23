----------------------------- MODULE InvalidModule -----------------------------
(* This module contains intentional syntax errors for testing *)

(* Error 1: Undefined operator reference *)
BadOp(x) == UndefinedOperator(x)

(* Error 2: Malformed theorem statement *)
THEOREM BadThm ASSUME TRUE PROVE TRUE

(* Error 3: Unbalanced parentheses *)
ParenError(x) == (x + 1

(* Error 4: Invalid proof step syntax *)
THEOREM ProofError == TRUE
PROOF
  <1>1. MissingEqualsOperator
  <1>2. QED

=============================================================================
