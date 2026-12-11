"""
app/guardrails/pipeline.py — orchestrates the full 6-layer guardrail pipeline around
every chat turn. This is what app/api/main.py (and, directly, the Streamlit UI when
running without FastAPI) calls.

    run_input_guardrails()  -> L1 gateway + L2 input rails
    (agent graph runs in between, itself gated by L4 on every tool call)
    run_output_guardrails() -> L6 output rails
"""
from __future__ import annotations

from app.guardrails.l1_gateway import gateway_check
from app.guardrails.l2_input_rails import run_l2_input_rails
from app.guardrails.l6_output_rails import run_l6_output_rails


def run_input_guardrails(raw_message: str, user_id: str) -> tuple:
    """Returns (clean_text, flags_dict). flags_dict["blocked"] is True if the
    request should be refused outright (rate limit, harmful content, off-topic)."""
    gw = gateway_check(user_id)
    if not gw["allowed"]:
        reason = "rate_limited" if not gw["rpm_ok"] else "daily_budget_exceeded"
        return "", {"blocked": True, "reason": reason}

    l2 = run_l2_input_rails(raw_message)
    if l2.blocked:
        return "", {"blocked": True, "reason": l2.reason}

    return l2.clean_text, {
        "blocked": False,
        "pii_found": l2.pii_found,
        "suspected_injection": l2.suspected_injection,
        "matched_injection_patterns": l2.matched_injection_patterns,
    }


def run_output_guardrails(raw_output: str, trace_id: str, allowed_citations: list = None) -> tuple:
    """Returns (final_text, flags_dict)."""
    result = run_l6_output_rails(raw_output, allowed_citations=allowed_citations)
    if result.blocked:
        return "I'm not able to share that response.", {"blocked": True, "reason": result.reason}
    return result.final_text, {"blocked": False, "flags": result.flags}
