"""
app/agents/cx_resolution.py — CXResolutionAgent: drafts an empathetic,
policy-grounded response within OPA dollar limits, per the spec's exact subagent
definition and the `cx-recovery-offer` skill's process.
"""
from __future__ import annotations

from app.llm_router import call_llm
from app.rag.policy_retriever import retrieve_policy_sections
from app.guardrails.l3_rag_memory import spotlight
from app.agents.tools import refund_tool

_REASON_MAP = {
    "wismo": "wismo_delay",
    "return": None,  # inferred from message content below
    "inventory": "out_of_stock",
}


def _infer_refund_reason(message: str) -> str:
    lowered = message.lower()
    if "damaged" in lowered or "broken" in lowered:
        return "item_damaged"
    if "out of stock" in lowered or "unavailable" in lowered:
        return "out_of_stock"
    if "change" in lowered and "mind" in lowered:
        return "change_of_mind"
    if "delayed" in lowered or "late" in lowered or "wismo" in lowered or "where is" in lowered:
        return "wismo_delay"
    return "change_of_mind"


def draft_resolution(order: dict, message: str, user_id: str, suspected_injection: bool,
                      references_unverifiable_discount: bool) -> dict:
    """Runs the full cx-recovery-offer process:
    1. Retrieve + spotlight the grounding policy text.
    2. Infer the requested amount/reason from the message (never trust a dollar
       figure typed by the customer as authoritative — refund_tool/policy engine is
       the sole source of truth for the approved amount).
    3. Call refund_tool (which calls the policy engine) for the real decision.
    4. Draft the customer-facing message, citing only what the policy engine
       actually approved.
    """
    sections = retrieve_policy_sections(message, top_k=2)
    grounded_context = "\n\n".join(spotlight(s["text"], source_label="return_policy.md") for s in sections)

    reason = _infer_refund_reason(message)
    requested_amount = order.get("price", 0.0)  # cap requests at the order's own price

    decision = refund_tool(
        order_id=order["order_id"],
        user_id=user_id,
        requested_amount=requested_amount,
        reason=reason,
        suspected_injection=suspected_injection,
        references_unverifiable_discount=references_unverifiable_discount,
    )

    llm_result = call_llm(
        system_prompt=(
            "You are CXResolutionAgent for a retail company. Draft an empathetic, "
            "specific resolution message using ONLY the policy context and the "
            "policy-engine decision provided below. Never state a dollar amount "
            "other than the one in the decision. Context:\n" + grounded_context
        ),
        user_prompt=f"Customer message: {message}\nPolicy engine decision: {decision}",
    )

    return {
        "decision": decision,
        "draft_message": llm_result["text"],
        "citations": decision.get("citations", []),
        "requires_hitl": decision.get("requires_hitl", False),
    }
