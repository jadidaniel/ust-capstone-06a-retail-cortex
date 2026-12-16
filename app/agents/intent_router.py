"""
app/agents/intent_router.py — IntentRouterAgent: classifies WISMO, Return,
Inventory, or Out-of-Scope, and blocks off-topic requests (per the spec's exact
subagent definition).
"""
from __future__ import annotations

import re

_INTENT_KEYWORDS = {
    "wismo": (
        "where is my order", "where is order", "where's my order", "where's order",
        "order status", "status of", "wismo", "track", "shipment", "delayed",
        "delivery status",
    ),
    "return": ("refund", "return", "money back", "replace", "exchange", "damaged"),
    "inventory": ("out of stock", "unavailable", "inventory", "warehouse", "available"),
}


def classify_intent(message: str) -> str:
    """Rule-based classifier: deterministic, testable, and zero-latency. (An earlier
    version made an LLM call whose result was discarded — pure latency on the <2s
    tier-1 path — so it was removed.)"""
    lowered = message.lower()

    for intent, keywords in _INTENT_KEYWORDS.items():
        if any(kw in lowered for kw in keywords):
            return intent
    # A bare order ID with no other signal ("ORD-1001?") is an order-status question.
    if extract_order_id(message):
        return "wismo"
    return "out_of_scope"


def extract_order_id(message: str) -> str:
    match = re.search(r"\bORD-\d+\b", message, re.IGNORECASE)
    return match.group(0).upper() if match else ""
