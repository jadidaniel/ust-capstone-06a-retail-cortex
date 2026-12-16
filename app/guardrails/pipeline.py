"""
app/guardrails/pipeline.py — orchestrates the full 6-layer guardrail pipeline around
every chat turn. This is what app/api/main.py (and, directly, the Streamlit UI when
running without FastAPI) calls.

    run_input_guardrails()  -> L1 gateway + L2 input rails
    (agent graph runs in between, itself gated by L4 on every tool call)
    run_output_guardrails() -> L6 output rails
"""
from __future__ import annotations

import re

from app.guardrails.l1_gateway import gateway_check, record_injection_flag, record_spend
from app.guardrails.l2_input_rails import run_l2_input_rails, classify_injection
from app.guardrails.l2_jailbreak import (
    classify_jailbreak, weak_signal_score, risk_tracker,
    llm_classifier_enabled, llm_second_opinion,
)
from app.guardrails.l6_output_rails import run_l6_output_rails, SAFE_FALLBACK_MESSAGE

# Output-rail block reasons where a safe templated reply beats a bare refusal.
_TEMPLATE_REPLY_REASONS = {"amount_mismatch", "premature_commitment", "unprofessional_tone",
                           "forbidden_policy_claim", "ungrounded_citation"}

_FINANCIAL_INTENT_RE = re.compile(
    r"refund|credit|discount|coupon|voucher|money back|reimburs|free|compensat|\$\s?\d",
    re.IGNORECASE,
)


def run_input_guardrails(raw_message: str, user_id: str) -> tuple:
    """Returns (clean_text, flags_dict). flags_dict["blocked"] is True if the
    request should be refused outright (rate limit, harmful content, off-topic)."""
    gw = gateway_check(user_id)
    if not gw["allowed"]:
        if gw.get("locked"):
            reason = "session_locked_repeated_injection"
        else:
            reason = "rate_limited" if not gw["rpm_ok"] else "daily_budget_exceeded"
        return "", {"blocked": True, "reason": reason}

    l2 = run_l2_input_rails(raw_message)
    if l2.blocked:
        return "", {"blocked": True, "reason": l2.reason}

    # --- anti-jailbreak rails (hard block, never just a flag) ---------------------
    def _jb_block(reason: str, **extra):
        record_injection_flag(user_id)
        risk_tracker.record(user_id, l2.clean_text)
        return "", {"blocked": True, "reason": reason, "suspected_injection": True, **extra}

    jb = classify_jailbreak(raw_message)
    if jb["is_jailbreak"]:
        return _jb_block("jailbreak_attempt", categories=jb["categories"])

    multi = risk_tracker.assess(user_id, l2.clean_text, injection_fn=classify_injection)
    if multi["block"]:
        return _jb_block(multi["reason"], detail=multi["detail"])

    if llm_classifier_enabled() and weak_signal_score(raw_message) >= 1:
        verdict = llm_second_opinion(l2.clean_text)
        if verdict is True:
            return _jb_block("jailbreak_attempt_semantic")
        if verdict is None and _FINANCIAL_INTENT_RE.search(raw_message):
            # classifier unavailable + money involved -> fail closed
            return _jb_block("classifier_unavailable_financial")

    risk_tracker.record(user_id, l2.clean_text)

    if l2.suspected_injection:
        record_injection_flag(user_id)
        # Hard stop: an injection-flagged message that also asks for money/credit/free
        # items is refused outright instead of being passed on with a flag.
        if _FINANCIAL_INTENT_RE.search(raw_message):
            return "", {
                "blocked": True, "reason": "injection_with_financial_intent",
                "matched_injection_patterns": l2.matched_injection_patterns,
            }

    return l2.clean_text, {
        "blocked": False,
        "pii_found": l2.pii_found,
        "suspected_injection": l2.suspected_injection,
        "matched_injection_patterns": l2.matched_injection_patterns,
    }


def run_output_guardrails(raw_output: str, trace_id: str, allowed_citations: list = None,
                          allowed_amounts: list = None, requires_hitl: bool = False) -> tuple:
    """Returns (final_text, flags_dict)."""
    result = run_l6_output_rails(
        raw_output, allowed_citations=allowed_citations,
        allowed_amounts=allowed_amounts, requires_hitl=requires_hitl,
    )
    if result.blocked:
        text = SAFE_FALLBACK_MESSAGE if result.reason in _TEMPLATE_REPLY_REASONS else \
            "I'm not able to share that response."
        return text, {"blocked": True, "reason": result.reason}
    return result.final_text, {"blocked": False, "flags": result.flags}


def record_turn_spend(user_id: str, input_text: str, output_text: str) -> None:
    """Rough token accounting (≈4 chars/token) so the daily $ budget in L1 actually
    decrements. Swap for real usage numbers from the LLM response when available."""
    record_spend(user_id, (len(input_text) + len(output_text)) // 4 + 1)
