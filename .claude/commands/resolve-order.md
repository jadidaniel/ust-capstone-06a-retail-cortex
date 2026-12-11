---
description: Investigate an order and draft a policy-grounded CX resolution for it.
argument-hint: <order_id>
---

Investigate order $ARGUMENTS and draft CX resolution.

Steps to follow:
1. Use the `order-lookup` skill to fetch the order, scoped to the current
   authenticated user's OBO `user_id`. If it is not found or not owned by the caller,
   stop and report that — do not guess or fabricate order details.
2. Use the `cx-recovery-offer` skill to evaluate eligibility against
   `data/policies/return_policy.md` and compute the resolution via
   `app/policy/refund_policy.py::evaluate_refund`.
3. If `requires_hitl=True`, create a pending entry in the `refund_requests` table
   (status `hitl_pending`) instead of resolving it, and say so explicitly.
4. Present the final resolution with its policy citation.
