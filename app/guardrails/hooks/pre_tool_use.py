#!/usr/bin/env python3
"""
app/guardrails/hooks/pre_tool_use.py — Claude Code PreToolUse hook.

Wired via .claude/settings.json to fire before order_lookup_tool / refund_tool /
inventory_substitute_tool. Reads the proposed tool call from stdin as JSON (the
shape Claude Code hooks receive: {"tool_name": ..., "tool_input": {...}}), runs the
OPA-style refund-cap + OBO policy check, and exits non-zero to BLOCK the call if the
policy engine denies it. This lets the same policy engine that governs the live app
also govern Claude Code's own tool use while a student/developer is building this
project interactively.
"""
import json
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from datetime import datetime, timezone
from app.policy.refund_policy import evaluate_refund, RefundContext


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        # No parseable input (e.g. invoked manually with no stdin) -> allow by
        # default rather than breaking the developer's session; the real app-level
        # enforcement in app/guardrails/l4_tool_policy.py is the hard gate for the
        # deployed service. This hook is a defense-in-depth convenience during
        # Claude Code development sessions, not the sole enforcement point.
        return 0

    tool_name = payload.get("tool_name", "")
    tool_input = payload.get("tool_input", {})

    if tool_name != "refund_tool":
        return 0

    try:
        ctx = RefundContext(
            order_id=tool_input["order_id"],
            user_id=tool_input["user_id"],
            order_owner_user_id=tool_input.get("order_owner_user_id", tool_input["user_id"]),
            order_price=float(tool_input.get("order_price", 0)),
            order_status=tool_input.get("order_status", "Delivered"),
            order_date=datetime.fromisoformat(tool_input.get("order_date", datetime.now(timezone.utc).isoformat())),
            requested_amount=float(tool_input["requested_amount"]),
            reason=tool_input.get("reason", ""),
            suspected_injection=bool(tool_input.get("suspected_injection", False)),
            references_unverifiable_discount=bool(tool_input.get("references_unverifiable_discount", False)),
        )
    except (KeyError, ValueError) as exc:
        print(f"PreToolUse hook: malformed refund_tool input, blocking: {exc}", file=sys.stderr)
        return 1

    decision = evaluate_refund(ctx)
    if not decision.allow:
        print(f"PreToolUse hook: BLOCKED refund_tool call — {decision.denial_reason}", file=sys.stderr)
        return 1
    if decision.requires_hitl:
        print(
            "PreToolUse hook: refund exceeds $50 auto-approve cap — requires "
            "Supervisor HITL; the tool may proceed only to file a pending request, "
            "never to execute the refund directly.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
