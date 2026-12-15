"""Admin-only, read-only customer/order overview.

This is a documented exception to the per-user OBO scoping rule (CLAUDE.md rule 2): it
is NOT an agent tool and must never be imported by app/agents/. It is only called from
the Admin tab of the Streamlit UI, requires the 'admin' role, selects no PII columns
(no customer_email), and every call is audit-logged by the caller.
"""
import os
import sqlite3

from app.agents.tools import DB_PATH


class AdminOnlyError(PermissionError):
    pass


def list_all_orders(role: str) -> list[dict]:
    """All orders across customers (newest first), plus the latest refund status per order."""
    if role != "admin":
        raise AdminOnlyError("admin role required")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT o.order_id, o.user_id, o.item, o.sku, o.status, o.warehouse, "
            "o.order_date, o.price, "
            "(SELECT r.status FROM refund_requests r WHERE r.order_id = o.order_id "
            " ORDER BY r.created_at DESC LIMIT 1) AS refund_status "
            "FROM orders o ORDER BY o.order_date DESC, o.order_id DESC"
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]
