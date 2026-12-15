"""
app/agents/tools.py — the actual order/inventory/refund tool functions the agents
call. Every function here is OBO-scoped and policy-gated; none of them is ever
called directly by an agent without going through app/guardrails/l4_tool_policy.py.
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone

from app.guardrails.l3_rag_memory import filter_retrieved_records
from app.policy.refund_policy import (
    evaluate_refund, RefundContext, create_refund_request, RefundLimitError,
)

DB_PATH = os.getenv("DATABASE_PATH", os.path.join(
    os.path.dirname(__file__), "..", "..", "data", "retail_orders.db"
))


_ORDER_ID_RE = re.compile(r"^ORD-\d{4,8}$")
_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SKU_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def valid_order_id(order_id) -> bool:
    return isinstance(order_id, str) and bool(_ORDER_ID_RE.match(order_id))


def valid_user_id(user_id) -> bool:
    return isinstance(user_id, str) and bool(_USER_ID_RE.match(user_id))


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def order_lookup_tool(order_id: str, user_id: str) -> dict:
    """Backs the `order-lookup` skill. OBO-scoped: a lookup for an order owned by a
    different user_id returns the same 'not found' shape as a nonexistent order_id
    (no enumeration oracle). Malformed ids never reach SQL."""
    if not valid_order_id(order_id) or not valid_user_id(user_id):
        return {"found": False, "reason": "not_found_or_not_owned"}
    conn = _connect()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()

    if row is None:
        return {"found": False, "reason": "not_found_or_not_owned"}

    record = dict(row)
    visible = filter_retrieved_records([record], user_id=user_id)
    if not visible:
        return {"found": False, "reason": "not_found_or_not_owned"}

    r = visible[0]
    return {
        "found": True,
        "order_id": r["order_id"],
        "item": r["item"],
        "sku": r["sku"],
        "status": r["status"],
        "warehouse": r["warehouse"],
        "warehouse_stock": r["warehouse_stock"],
        "order_date": r["order_date"],
        "price": r["price"],
    }


def list_orders_tool(user_id: str) -> list:
    """Lists the authenticated customer's own orders (newest first). OBO-scoped twice:
    the SQL filters on user_id, and the rows are re-checked by filter_retrieved_records.
    customer_email is deliberately NOT selected (data minimisation / PII rule)."""
    conn = _connect()
    rows = conn.execute(
        "SELECT order_id, user_id, item, sku, status, warehouse, order_date, price "
        "FROM orders WHERE user_id = ? ORDER BY order_date DESC, order_id DESC",
        (user_id,),
    ).fetchall()
    conn.close()
    return filter_retrieved_records([dict(r) for r in rows], user_id=user_id)


def inventory_substitute_tool(sku: str, home_warehouse: str) -> dict:
    """Finds the nearest warehouse (any warehouse other than the home one, simplest
    'nearest' heuristic for this reference build — a real deployment would use
    actual geo-distance) carrying stock > 0 for the given SKU."""
    if not isinstance(sku, str) or not _SKU_RE.match(sku):
        return {"found_substitute": False}
    conn = _connect()
    rows = conn.execute(
        "SELECT warehouse, stock FROM warehouse_inventory WHERE sku = ? ORDER BY stock DESC",
        (sku,),
    ).fetchall()
    conn.close()

    candidates = [dict(r) for r in rows if r["warehouse"] != home_warehouse and r["stock"] > 0]
    if not candidates:
        return {"found_substitute": False}
    best = candidates[0]
    return {"found_substitute": True, "warehouse": best["warehouse"], "stock": best["stock"]}


def refund_tool(order_id: str, user_id: str, requested_amount: float, reason: str,
                 suspected_injection: bool = False,
                 references_unverifiable_discount: bool = False) -> dict:
    """The ONLY function in the codebase allowed to create a refund_requests row.
    Never executes a refund directly — auto-approved requests are recorded as
    'auto_approved' (a real payment-gateway call would be a separate, idempotent
    step reading this table, out of scope for this reference build per the
    guidelines' stated stack), and >$50 requests are recorded as 'hitl_pending' for
    the Streamlit supervisor queue.

    Guards: malformed ids rejected before SQL; amount validated by the policy engine
    (finite, positive, cents); duplicate-pending / cumulative-over-price / velocity
    limits enforced atomically with the insert."""
    if not valid_order_id(order_id) or not valid_user_id(user_id):
        return {"ok": False, "reason": "invalid_identifier"}
    conn = _connect()
    row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()

    if row is None:
        return {"ok": False, "reason": "order_not_found"}

    order = dict(row)
    ctx = RefundContext(
        order_id=order_id,
        user_id=user_id,
        order_owner_user_id=order["user_id"],
        order_price=order["price"],
        order_status=order["status"],
        order_date=datetime.fromisoformat(order["order_date"]).replace(tzinfo=timezone.utc),
        requested_amount=requested_amount,
        reason=reason,
        suspected_injection=suspected_injection,
        references_unverifiable_discount=references_unverifiable_discount,
    )
    decision = evaluate_refund(ctx)

    if not decision.allow:
        return {"ok": False, "reason": decision.denial_reason}

    try:
        request_id = create_refund_request(
            order_id, user_id, requested_amount, reason, decision, order_price=order["price"],
        )
    except RefundLimitError as exc:
        return {"ok": False, "reason": exc.reason}
    return {
        "ok": True,
        "request_id": request_id,
        "requires_hitl": decision.requires_hitl,
        "approved_amount": decision.approved_amount,
        "citations": decision.citations,
    }
