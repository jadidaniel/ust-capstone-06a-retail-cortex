"""
app/guardrails/erasure.py — GDPR / India DPDP right-to-erasure and retention purge.

Financial/order records may need to be retained for accounting, so erasure
*pseudonymises* them (the person can no longer be identified) instead of deleting rows
that other records reference. Direct identifiers (email) are wiped, user ids are
replaced by a one-way pseudonym, and the user's audit-log entries are rewritten.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from app.guardrails import audit
from app.policy.refund_policy import DB_PATH

RETENTION_DAYS = int(os.getenv("DATA_RETENTION_DAYS", "365"))


def _pseudonym(user_id: str) -> str:
    return "erased-" + hashlib.sha256(user_id.encode()).hexdigest()[:12]


def erase_user_data(user_id: str) -> dict:
    pseudo = _pseudonym(user_id)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        with conn:
            orders = conn.execute(
                "UPDATE orders SET user_id = ?, customer_email = 'erased' WHERE user_id = ?",
                (pseudo, user_id),
            ).rowcount
            refunds = conn.execute(
                "UPDATE refund_requests SET user_id = ? WHERE user_id = ?", (pseudo, user_id),
            ).rowcount
    finally:
        conn.close()

    log_lines = 0
    path = audit._LOG_PATH
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
        out = []
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                out.append(line)
                continue
            if rec.get("user_id") == user_id:
                rec["user_id"] = pseudo
                log_lines += 1
            out.append(json.dumps(rec, default=str) + "\n")
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(out)

    audit.emit_audit_event("erasure", pseudo, "user_erased",
                           {"orders": orders, "refund_requests": refunds, "log_entries": log_lines})
    return {"erased": True, "pseudonym": pseudo, "orders": orders,
            "refund_requests": refunds, "audit_log_entries": log_lines}


def purge_expired_records(retention_days: int = RETENTION_DAYS) -> dict:
    """Retention TTL: delete resolved refund requests older than the window."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        with conn:
            n = conn.execute(
                "DELETE FROM refund_requests WHERE created_at < ? AND status NOT IN ('hitl_pending')",
                (cutoff,),
            ).rowcount
    finally:
        conn.close()
    return {"purged_refund_requests": n, "cutoff": cutoff}
