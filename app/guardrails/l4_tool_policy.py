"""
app/guardrails/l4_tool_policy.py — L4 Tool Policy, Controls #12-#15:
  12. OBO User-Scoped Tokens
  13. Cedar/OPA Policy-as-Code          -> delegates to app/policy/refund_policy.py
  14. Human-in-the-Loop (HITL)          -> delegates to app/policy/refund_policy.py
  15. MCP Pinning & Description Scan

This module is the single gate every tool call passes through (CLAUDE.md rule 7).
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Callable

from app.guardrails.audit import emit_audit_event


# ---------------------------------------------------------------------------
# Control #12 — OBO User-Scoped Tokens (enforcement wrapper around any tool)
# ---------------------------------------------------------------------------

class ConfusedDeputyError(Exception):
    """Raised when a tool call would act on behalf of a different user than the
    authenticated caller — the "confused deputy" privilege-escalation pattern."""


def log_obo_violation(trace_id: str, caller_user_id: str, attempted_target_user_id: str) -> None:
    emit_audit_event(
        trace_id, caller_user_id, "obo_violation_blocked",
        {"attempted_target_user_id": attempted_target_user_id},
    )


def enforce_obo(trace_id: str, caller_user_id: str, target_user_id: str) -> None:
    if caller_user_id != target_user_id:
        log_obo_violation(trace_id, caller_user_id, target_user_id)
        raise ConfusedDeputyError(
            f"caller {caller_user_id!r} attempted to act on behalf of {target_user_id!r}"
        )


def gated_tool_call(trace_id: str, caller_user_id: str, target_user_id: str, fn: Callable, *args, **kwargs):
    """Wrap any tool function so it can never execute without an OBO check first.
    Every order/inventory/refund tool in app/agents/tools.py is called through this."""
    enforce_obo(trace_id, caller_user_id, target_user_id)
    return fn(*args, **kwargs)


# ---------------------------------------------------------------------------
# Excessive-agency guard — per-intent tool allowlist
# ---------------------------------------------------------------------------

class ToolNotAllowedError(Exception):
    pass


INTENT_TOOL_ALLOWLIST = {
    "wismo": frozenset({"order_lookup_tool"}),
    "inventory": frozenset({"order_lookup_tool", "inventory_substitute_tool"}),
    "return": frozenset({"order_lookup_tool", "refund_tool"}),
    "out_of_scope": frozenset(),
}


def assert_tool_allowed(trace_id: str, user_id: str, intent: str, tool_name: str) -> None:
    """A WISMO question can never reach refund_tool, whatever the model/prompt says."""
    if tool_name not in INTENT_TOOL_ALLOWLIST.get(intent, frozenset()):
        emit_audit_event(trace_id, user_id, "tool_not_allowed_for_intent",
                         {"intent": intent, "tool": tool_name})
        raise ToolNotAllowedError(f"tool {tool_name!r} not allowed for intent {intent!r}")


# ---------------------------------------------------------------------------
# Control #15 — MCP Pinning & Description Scan
# ---------------------------------------------------------------------------

# Expected (pinned) tool descriptions / server identities, hashed, so a "rug pull"
# (a server silently changing its tool description or args after initial approval)
# or a typosquatted/shadowing server is detected at startup rather than trusted blindly.
_PINNED_MCP_MANIFEST_PATH = os.path.join(os.path.dirname(__file__), "mcp_pins.json")


def _hash_manifest(servers: dict) -> dict:
    return {
        name: hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
        for name, cfg in servers.items()
    }


def pin_mcp_manifest(mcp_config: dict) -> None:
    """Call once, out of band, when a server config is first reviewed and trusted."""
    pins = _hash_manifest(mcp_config.get("mcpServers", {}))
    with open(_PINNED_MCP_MANIFEST_PATH, "w") as f:
        json.dump(pins, f, indent=2)


@dataclass
class McpScanResult:
    ok: bool
    changed_servers: list
    new_unpinned_servers: list


def scan_mcp_manifest(mcp_config: dict) -> McpScanResult:
    """Call at startup (and in CI) before trusting any MCP server. Flags any server
    whose command/args/description changed since it was pinned (rug pull / tool
    poisoning / typosquatting), and any server present that was never reviewed."""
    current = _hash_manifest(mcp_config.get("mcpServers", {}))

    if not os.path.exists(_PINNED_MCP_MANIFEST_PATH):
        return McpScanResult(ok=False, changed_servers=[], new_unpinned_servers=list(current.keys()))

    with open(_PINNED_MCP_MANIFEST_PATH) as f:
        pinned = json.load(f)

    changed = [name for name, h in current.items() if name in pinned and pinned[name] != h]
    new_unpinned = [name for name in current if name not in pinned]

    return McpScanResult(ok=(not changed and not new_unpinned), changed_servers=changed, new_unpinned_servers=new_unpinned)
