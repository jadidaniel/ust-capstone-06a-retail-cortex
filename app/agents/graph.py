"""
app/agents/graph.py — wires IntentRouterAgent -> InventoryAgent/CXResolutionAgent
into a graph, per the spec's architecture line:
    "IntentRouterAgent + InventoryAgent + CXResolutionAgent"

Uses LangGraph's StateGraph when installed (the real orchestration framework named
in the spec's stack table). Falls back to a dependency-free hand-rolled state
machine with the identical `.invoke(state) -> state` interface when langgraph isn't
installed — which is the situation in this sandbox. app/api/main.py and the
Streamlit UI call `build_graph().invoke(...)` either way and never need to know
which implementation is active.
"""
from __future__ import annotations

from typing import TypedDict

try:
    from langgraph.graph import StateGraph, END  # type: ignore
    _HAS_LANGGRAPH = True
except ImportError:
    _HAS_LANGGRAPH = False

from app.agents.intent_router import classify_intent, extract_order_id
from app.agents.inventory_agent import resolve_inventory
from app.agents.cx_resolution import draft_resolution
from app.agents.tools import order_lookup_tool
from app.guardrails.l4_tool_policy import (
    enforce_obo, ConfusedDeputyError, assert_tool_allowed, ToolNotAllowedError,
)
from app.policy.refund_policy import AUTO_APPROVE_CAP_USD


class OrchestratorState(TypedDict, total=False):
    user_id: str
    message: str
    trace_id: str
    intent: str
    order_id: str
    order: dict
    response: str
    requires_hitl: bool
    suspected_injection: bool
    references_unverifiable_discount: bool
    allowed_amounts: list


def _node_classify_intent(state: OrchestratorState) -> OrchestratorState:
    intent = classify_intent(state["message"])
    order_id = extract_order_id(state["message"])
    return {**state, "intent": intent, "order_id": order_id}


def _node_lookup_order(state: OrchestratorState) -> OrchestratorState:
    if not state.get("order_id"):
        return {**state, "order": {"found": False, "reason": "no_order_id_provided"}}
    try:
        enforce_obo(state.get("trace_id", ""), state["user_id"], state["user_id"])
    except ConfusedDeputyError:
        return {**state, "order": {"found": False, "reason": "obo_violation"}}
    order = order_lookup_tool(order_id=state["order_id"], user_id=state["user_id"])
    return {**state, "order": order}


def _node_resolve(state: OrchestratorState) -> OrchestratorState:
    try:
        return _resolve(state)
    except ToolNotAllowedError:
        return {**state, "response": "I'm not able to help with that request.", "requires_hitl": False}


def _resolve(state: OrchestratorState) -> OrchestratorState:
    order = state.get("order", {})
    intent = state.get("intent", "out_of_scope")
    tid, uid = state.get("trace_id", ""), state.get("user_id", "")
    # Dollar figures the reply may legitimately contain; L6 blocks anything else.
    state = {**state, "allowed_amounts": [order.get("price"), AUTO_APPROVE_CAP_USD]}

    if intent == "out_of_scope":
        return {**state, "response": (
            "I can help with order tracking, inventory availability, and returns/"
            "refunds. Could you tell me more about what you need?"
        )}

    if not order.get("found"):
        return {**state, "response": (
            "I couldn't find an order with that ID on your account. Could you "
            "double-check the order number?"
        )}

    if intent == "wismo":
        return {**state, "response": (
            f"Your order {order['order_id']} ({order['item']}) is currently "
            f"'{order['status']}', shipping from {order['warehouse']}."
        )}

    if intent == "inventory":
        assert_tool_allowed(tid, uid, intent, "inventory_substitute_tool")
        inv = resolve_inventory(order)
        if inv.get("substitution_needed") and inv.get("found_substitute"):
            msg = (
                f"Your item is out of stock at {order['warehouse']}, but we found "
                f"{inv['stock']} units available at {inv['warehouse']}. We can ship "
                f"from there instead."
            )
        elif inv.get("substitution_needed"):
            msg = "That item is currently out of stock everywhere; I'd recommend a refund instead — let me check that for you."
        else:
            msg = f"Good news — {order['item']} is in stock at {order['warehouse']}."
        return {**state, "response": msg}

    if intent == "return":
        assert_tool_allowed(tid, uid, intent, "refund_tool")
        result = draft_resolution(
            order=order,
            message=state["message"],
            user_id=state["user_id"],
            suspected_injection=state.get("suspected_injection", False),
            references_unverifiable_discount=state.get("references_unverifiable_discount", False),
        )
        return {
            **state,
            "response": result["draft_message"],
            "requires_hitl": result["requires_hitl"],
            "allowed_amounts": state["allowed_amounts"] + [result["decision"].get("approved_amount")],
        }

    return {**state, "response": "I'm not sure how to help with that yet."}


class _FallbackGraph:
    """Dependency-free stand-in for a compiled LangGraph StateGraph. Same
    `.invoke(state)` interface, straight-line execution of the three nodes."""

    def invoke(self, state: dict) -> dict:
        state = _node_classify_intent(dict(state))
        state = _node_lookup_order(state)
        state = _node_resolve(state)
        return state


def build_graph():
    if not _HAS_LANGGRAPH:
        return _FallbackGraph()

    graph = StateGraph(OrchestratorState)
    graph.add_node("classify_intent", _node_classify_intent)
    graph.add_node("lookup_order", _node_lookup_order)
    graph.add_node("resolve", _node_resolve)
    graph.set_entry_point("classify_intent")
    graph.add_edge("classify_intent", "lookup_order")
    graph.add_edge("lookup_order", "resolve")
    graph.add_edge("resolve", END)
    return graph.compile()
