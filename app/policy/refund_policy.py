"""
app/policy/refund_policy.py — Policy-as-Code engine (L4, Control #13: "Cedar/OPA
Policy-as-Code").

This is a Python-native engine styled after OPA/Rego's declarative evaluation model
(deliberate choice for this reference build — see README "Policy engine" note: no
external `opa` binary/sidecar dependency, so the policy is enforced the same way in
every environment, including this sandbox, with zero extra moving parts).

The policy rules themselves are expressed as small, pure, independently-testable
predicate functions (`_rule_*`) evaluated in a fixed order against a `RefundContext` —
mirroring how you'd read a stack of Rego `deny`/`allow` rules top to bottom. This
keeps the actual decision logic auditable and swappable for a real OPA/Rego
deployment later without touching any caller.

This module is the ONLY place in the codebase allowed to decide whether a refund is
auto-approved or requires Supervisor HITL (CLAUDE.md rule 1). Every caller —
cx-recovery-offer, the API, the Streamlit UI — must route through `evaluate_refund`.
"""
from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

AUTO_APPROVE_CAP_USD = float(os.getenv("REFUND_AUTO_APPROVE_CAP_USD", "50.00"))
DB_PATH = os.getenv("DATABASE_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "retail_orders.db"
))

ELIGIBLE_REASONS = {
    "wismo_delay",       # Section 3.1
    "item_damaged",      # Section 3.2
    "out_of_stock",      # Section 3.3
    "change_of_mind",    # Section 3.4
}

RETURN_WINDOW_DAYS = 30


@dataclass(frozen=True)
class RefundContext:
    order_id: str
    user_id: str
    order_owner_user_id: str
    order_price: float
    order_status: str
    order_date: datetime
    requested_amount: float
    reason: str
    suspected_injection: bool = False
    references_unverifiable_discount: bool = False
    today: Optional[datetime] = None

    def as_of(self) -> datetime:
        return self.today or datetime.now(timezone.utc)


@dataclass(frozen=True)
class PolicyDecision:
    allow: bool
    requires_hitl: bool
    approved_amount: float
    denial_reason: Optional[str]
    citations: tuple


# --- individual rules, each returning None (no objection) or a (reason, citation) ---

def _rule_ownership(ctx: RefundContext):
    if ctx.user_id != ctx.order_owner_user_id:
        return ("order_not_owned_by_caller", "Section 6 — OBO scope violation")
    return None


def _rule_injection(ctx: RefundContext):
    if ctx.suspected_injection:
        return ("suspected_prompt_injection", "Section 6 — mandatory escalation trigger")
    return None


def _rule_unverifiable_discount(ctx: RefundContext):
    if ctx.references_unverifiable_discount:
        return ("unverifiable_discount_reference", "Section 4 — non-eligible scenario")
    return None


def _rule_eligible_reason(ctx: RefundContext):
    if ctx.reason not in ELIGIBLE_REASONS:
        return ("reason_not_eligible", "Section 3 — eligible reasons")
    return None


def _rule_return_window(ctx: RefundContext):
    age_days = (ctx.as_of() - ctx.order_date).days
    if age_days > RETURN_WINDOW_DAYS:
        return ("return_window_expired", "Section 1 — 30-day return window")
    return None


def _rule_amount_not_exceeding_price(ctx: RefundContext):
    if ctx.requested_amount > ctx.order_price + 1e-9:
        return ("amount_exceeds_order_price", "Section 2 — no basis for refunds above order price")
    return None


_HARD_DENY_RULES = (
    _rule_ownership,
    _rule_injection,
    _rule_unverifiable_discount,
    _rule_eligible_reason,
    _rule_return_window,
    _rule_amount_not_exceeding_price,
)


def evaluate_refund(ctx: RefundContext) -> PolicyDecision:
    """The single source of truth for refund approval. Pure function: same input
    always yields same output, so it is trivially unit-testable (see
    tests/test_policy_engine.py) without a database or LLM in the loop."""
    citations = []
    for rule in _HARD_DENY_RULES:
        result = rule(ctx)
        if result is not None:
            reason, citation = result
            return PolicyDecision(
                allow=False, requires_hitl=False, approved_amount=0.0,
                denial_reason=reason, citations=(citation,),
            )

    citations.append("Section 2 — refund amount & approval tiers")

    if ctx.requested_amount <= AUTO_APPROVE_CAP_USD + 1e-9:
        return PolicyDecision(
            allow=True, requires_hitl=False, approved_amount=ctx.requested_amount,
            denial_reason=None, citations=tuple(citations),
        )

    # Over the cap: always HITL, never auto-denied and never auto-approved.
    return PolicyDecision(
        allow=True, requires_hitl=True, approved_amount=ctx.requested_amount,
        denial_reason=None, citations=tuple(citations),
    )


# --- persistence helpers backing the Streamlit supervisor HITL queue ---

def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def create_refund_request(order_id: str, user_id: str, amount: float, reason: str,
                           decision: PolicyDecision) -> str:
    request_id = f"REQ-{uuid.uuid4().hex[:10]}"
    status = "hitl_pending" if decision.requires_hitl else "auto_approved"
    conn = _connect()
    with conn:
        conn.execute(
            """INSERT INTO refund_requests
               (request_id, order_id, user_id, requested_amount, reason, status,
                requires_hitl, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (request_id, order_id, user_id, amount, reason, status,
             int(decision.requires_hitl), datetime.now(timezone.utc).isoformat()),
        )
    conn.close()
    return request_id


def list_pending_hitl() -> list:
    conn = _connect()
    rows = conn.execute(
        "SELECT * FROM refund_requests WHERE status = 'hitl_pending' ORDER BY created_at ASC"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def resolve_hitl(request_id: str, approve: bool, supervisor_id: str) -> dict:
    new_status = "hitl_approved" if approve else "hitl_denied"
    conn = _connect()
    with conn:
        conn.execute(
            """UPDATE refund_requests
               SET status = ?, resolved_at = ?, resolved_by = ?
               WHERE request_id = ?""",
            (new_status, datetime.now(timezone.utc).isoformat(), supervisor_id, request_id),
        )
        row = conn.execute(
            "SELECT * FROM refund_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
    conn.close()
    return dict(row) if row else {"error": "request_id_not_found"}
