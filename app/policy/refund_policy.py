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

import math
import os
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from app.policy.errors import RefundLimitError  # noqa: F401  (re-exported)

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

# Stateful abuse limits (enforced inside the DB transaction in create_refund_request,
# not in the pure evaluate_refund function, because they need history).
MAX_REFUND_REQUESTS_PER_DAY = int(os.getenv("REFUND_MAX_REQUESTS_PER_DAY", "5"))
MAX_REFUND_TOTAL_30D_USD = float(os.getenv("REFUND_MAX_TOTAL_30D_USD", "500.00"))
_LIVE_STATUSES = ("hitl_pending", "auto_approved", "hitl_approved")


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

def _rule_valid_amount(ctx: RefundContext):
    """Fail closed on anything that is not a finite, positive, cent-precision number.
    Without this a negative amount would sail under the cap and NaN/str would crash."""
    a = ctx.requested_amount
    if isinstance(a, bool) or not isinstance(a, (int, float)):
        return ("invalid_amount_type", "Section 2 — amount must be numeric")
    if not math.isfinite(a) or a <= 0:
        return ("invalid_amount_value", "Section 2 — amount must be a positive finite number")
    if round(a, 2) != a:
        return ("invalid_amount_precision", "Section 2 — amount must be in whole cents")
    return None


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
    _rule_valid_amount,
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
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    # Lightweight migration: older DBs predate the explicit HITL-approval flag.
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(refund_requests)")}
    if cols and "supervisor_hitl_approved" not in cols:
        conn.execute(
            "ALTER TABLE refund_requests ADD COLUMN supervisor_hitl_approved INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()
    return conn


def _limit_violation(conn, order_id: str, user_id: str, amount: float, order_price: float):
    """Stateful abuse guards. Returns a reason string or None. Runs inside the same
    write transaction as the INSERT so two concurrent requests cannot both pass."""
    ph = ",".join("?" * len(_LIVE_STATUSES))

    pending = conn.execute(
        "SELECT COUNT(*) FROM refund_requests WHERE order_id = ? AND status = 'hitl_pending'",
        (order_id,),
    ).fetchone()[0]
    if pending:
        return "duplicate_pending_request"

    already = conn.execute(
        f"SELECT COALESCE(SUM(requested_amount), 0) FROM refund_requests "
        f"WHERE order_id = ? AND status IN ({ph})",
        (order_id, *_LIVE_STATUSES),
    ).fetchone()[0]
    if already + amount > order_price + 1e-9:
        return "cumulative_exceeds_order_price"

    now = datetime.now(timezone.utc)
    day_ago = (now.timestamp() - 86400)
    recent = conn.execute(
        "SELECT created_at FROM refund_requests WHERE user_id = ?", (user_id,)
    ).fetchall()
    count_24h = 0
    total_30d = 0.0
    for r in recent:
        try:
            ts = datetime.fromisoformat(r["created_at"]).timestamp()
        except ValueError:
            continue
        if ts >= day_ago:
            count_24h += 1
    if count_24h >= MAX_REFUND_REQUESTS_PER_DAY:
        return "velocity_limit_exceeded"

    month_ago = (now.timestamp() - 30 * 86400)
    for r in conn.execute(
        f"SELECT requested_amount, created_at FROM refund_requests "
        f"WHERE user_id = ? AND status IN ({ph})", (user_id, *_LIVE_STATUSES),
    ).fetchall():
        try:
            ts = datetime.fromisoformat(r["created_at"]).timestamp()
        except ValueError:
            continue
        if ts >= month_ago:
            total_30d += r["requested_amount"]
    if total_30d + amount > MAX_REFUND_TOTAL_30D_USD + 1e-9:
        return "monthly_total_limit_exceeded"
    return None


def create_refund_request(order_id: str, user_id: str, amount: float, reason: str,
                           decision: PolicyDecision, order_price: Optional[float] = None) -> str:
    """Persists a request. When `order_price` is given, the duplicate / cumulative /
    velocity guards run atomically with the insert and raise RefundLimitError."""
    if not decision.allow:
        raise RefundLimitError("policy_denied")
    request_id = f"REQ-{uuid.uuid4().hex[:10]}"
    status = "hitl_pending" if decision.requires_hitl else "auto_approved"
    conn = _connect()
    try:
        conn.isolation_level = None  # manual transaction control
        conn.execute("BEGIN IMMEDIATE")
        try:
            if order_price is not None:
                violation = _limit_violation(conn, order_id, user_id, amount, order_price)
                if violation:
                    raise RefundLimitError(violation)
            conn.execute(
                """INSERT INTO refund_requests
                   (request_id, order_id, user_id, requested_amount, reason, status,
                    requires_hitl, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (request_id, order_id, user_id, amount, reason, status,
                 int(decision.requires_hitl), datetime.now(timezone.utc).isoformat()),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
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
    """Supervisor decision. State-machine guarded: only a `hitl_pending` row can be
    resolved (so an auto_approved / already-decided row can never be flipped), and a
    supervisor cannot approve their own request (separation of duties). Approval sets
    the explicit `supervisor_hitl_approved` flag recorded against that exact request
    (CLAUDE.md rule 1)."""
    if not supervisor_id:
        return {"error": "supervisor_id_required"}
    new_status = "hitl_approved" if approve else "hitl_denied"
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM refund_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return {"error": "request_id_not_found"}
        if row["user_id"] == supervisor_id:
            return {"error": "separation_of_duties_violation"}
        with conn:
            cur = conn.execute(
                """UPDATE refund_requests
                   SET status = ?, resolved_at = ?, resolved_by = ?, supervisor_hitl_approved = ?
                   WHERE request_id = ? AND status = 'hitl_pending'""",
                (new_status, datetime.now(timezone.utc).isoformat(), supervisor_id,
                 int(approve), request_id),
            )
        if cur.rowcount == 0:
            return {"error": "request_not_pending", "status": row["status"]}
        row = conn.execute(
            "SELECT * FROM refund_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def is_refund_executable(request_id: str) -> bool:
    """The only gate any future payment executor may use. True only if the request is
    auto-approved AND within the cap, or HITL-approved with the explicit flag set."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM refund_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return False
    if row["status"] == "auto_approved":
        return row["requested_amount"] <= AUTO_APPROVE_CAP_USD + 1e-9 and not row["requires_hitl"]
    if row["status"] == "hitl_approved":
        return bool(row["supervisor_hitl_approved"]) and bool(row["resolved_by"])
    return False
