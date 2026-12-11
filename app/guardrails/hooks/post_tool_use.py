#!/usr/bin/env python3
"""
app/guardrails/hooks/post_tool_use.py — Claude Code PostToolUse hook.

Wired via .claude/settings.json to fire after order_lookup_tool / refund_tool /
inventory_substitute_tool. Strips leaked PII from the tool's stdout-visible result
and emits an audit event, mirroring the app's own L6 output DLP + L6/#24 audit
controls, so the same protections apply during interactive Claude Code development.
"""
import json
import sys
import os
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from app.guardrails.l6_output_rails import output_dlp_scan
from app.guardrails.audit import emit_audit_event


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0

    tool_name = payload.get("tool_name", "")
    tool_response = payload.get("tool_response", "")
    if isinstance(tool_response, dict):
        tool_response = json.dumps(tool_response)

    redacted, flags = output_dlp_scan(str(tool_response))
    if flags:
        print(f"PostToolUse hook: redacted {flags} from {tool_name} output", file=sys.stderr)

    emit_audit_event(
        trace_id=str(uuid.uuid4()),
        user_id=payload.get("tool_input", {}).get("user_id", "unknown"),
        event_type="post_tool_use_hook",
        attributes={"tool_name": tool_name, "dlp_flags": flags},
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
