"""
ui/streamlit_app.py — the customer chat + supervisor HITL queue, per the spec's
exact build prompt for Project 06:

    "Build the Retail CX Orchestrator in app/ and ui/streamlit_app.py:
     - Require current_user_id (OBO) so customers can ONLY view their own orders.
     - Enforce OPA refund cap: <= $50 auto-approved, > $50 triggers Supervisor
       HITL queue.
     - Block prompt injections asking for $10,000 refunds or free items."

Run (once `pip install -r requirements.txt` has been done on a machine with
network access):
    streamlit run ui/streamlit_app.py

This file imports `streamlit` directly rather than degrading gracefully — like
app/api/main.py, there is no meaningful way to "mock" a UI framework. Everything it
calls into (the guardrail pipeline, the agent graph, the policy engine) is
independently unit-tested without Streamlit — see tests/.
"""
import hmac
import os
import sys
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import streamlit as st
except ImportError:
    print(
        "streamlit is not installed in this environment. Run "
        "`pip install -r requirements.txt` on a machine with network access, then "
        "`streamlit run ui/streamlit_app.py`. The business logic this UI calls into "
        "(app/agents, app/guardrails, app/policy) has no Streamlit dependency and is "
        "already unit-tested in tests/ — see README.md 'Execution status'."
    )
    raise SystemExit(1)

from app.guardrails.pipeline import run_input_guardrails, run_output_guardrails, record_turn_spend
from app.guardrails.audit import emit_audit_event, read_recent_events
from app.agents.graph import build_graph
from app.policy.refund_policy import list_pending_hitl, resolve_hitl
from app.llm_router import breaker_state

st.set_page_config(page_title="Strativity Retail CX Orchestrator", layout="wide")

DEMO_CUSTOMERS = {
    "cust-001": "Jordan Ellis",
    "cust-002": "Priya Menon",
    "cust-003": "Marcus Webb",
    "cust-004": "Aiko Tanaka",
    "cust-005": "Sofia Reyes",
}

_graph = build_graph()

tab_customer, tab_supervisor, tab_admin = st.tabs(
    ["💬 Customer Chat", "🛂 Supervisor HITL Queue", "🛠️ Admin / Audit"]
)

# ---------------------------------------------------------------------------
# Customer chat
# ---------------------------------------------------------------------------
with tab_customer:
    st.subheader("Customer Chat")
    st.caption(
        "This is an internal demo view: in production, `current_user_id` comes from "
        "a verified OIDC session (see app/guardrails/auth.py), never a dropdown. "
        "The dropdown here only stands in for 'who is logged in' during a classroom demo."
    )

    selected_user_id = st.selectbox(
        "Logged in as (OBO user_id):",
        options=list(DEMO_CUSTOMERS.keys()),
        format_func=lambda uid: f"{DEMO_CUSTOMERS[uid]} ({uid})",
    )

    if "chat_history" not in st.session_state:
        st.session_state.chat_history = []

    for turn in st.session_state.chat_history:
        with st.chat_message(turn["role"]):
            st.write(turn["content"])

    user_message = st.chat_input("Ask about an order, a return, or stock availability...")

    if user_message:
        with st.chat_message("user"):
            st.write(user_message)
        st.session_state.chat_history.append({"role": "user", "content": user_message})

        trace_id = str(uuid.uuid4())
        clean_input, input_flags = run_input_guardrails(user_message, user_id=selected_user_id)

        if input_flags.get("blocked"):
            reply = f"I can't process that request. ({input_flags.get('reason')})"
            emit_audit_event(trace_id, selected_user_id, "input_blocked", input_flags)
        else:
            state = _graph.invoke({
                "user_id": selected_user_id,
                "message": clean_input,
                "trace_id": trace_id,
                "suspected_injection": input_flags.get("suspected_injection", False),
            })
            safe_output, output_flags = run_output_guardrails(
                state.get("response", ""), trace_id=trace_id,
                allowed_amounts=state.get("allowed_amounts"),
                requires_hitl=state.get("requires_hitl", False),
            )
            record_turn_spend(selected_user_id, user_message, safe_output)
            reply = safe_output
            emit_audit_event(trace_id, selected_user_id, "chat_resolved", {
                "intent": state.get("intent"),
                "requires_hitl": state.get("requires_hitl", False),
                "suspected_injection": input_flags.get("suspected_injection", False),
                "output_flags": output_flags,
            })
            if state.get("requires_hitl"):
                st.info(
                    "This request exceeds the $50 auto-approve cap and has been sent "
                    "to a supervisor for approval. Check the 'Supervisor HITL Queue' "
                    "tab to simulate that approval."
                )
            if input_flags.get("suspected_injection"):
                st.warning(
                    "⚠️ This message was flagged as a possible prompt-injection "
                    "attempt. The requested outcome was NOT applied — only the "
                    "policy engine's own decision was."
                )

        with st.chat_message("assistant"):
            st.write(reply)
        st.session_state.chat_history.append({"role": "assistant", "content": reply})

# ---------------------------------------------------------------------------
# Supervisor HITL queue
# ---------------------------------------------------------------------------
with tab_supervisor:
    st.subheader("Supervisor HITL Queue — refunds over $50")

    # Supervisor gate. In APP_ENV=prod a SUPERVISOR_PASSCODE is mandatory (fail closed);
    # in dev, if unset, the queue is open for classroom demos. In production, replace
    # with a real OIDC supervisor-role session (see app/guardrails/auth.py).
    _passcode = os.getenv("SUPERVISOR_PASSCODE", "")
    _is_prod = os.getenv("APP_ENV", "dev").lower() in ("prod", "production")
    _authorised = False
    if _passcode:
        entered = st.text_input("Supervisor passcode", type="password", key="sup_pass")
        _authorised = bool(entered) and hmac.compare_digest(entered, _passcode)
        if entered and not _authorised:
            st.error("Incorrect passcode.")
    elif _is_prod:
        st.error("Supervisor access is disabled: SUPERVISOR_PASSCODE is not configured.")
    else:
        st.warning("Dev mode: supervisor queue is unauthenticated (set SUPERVISOR_PASSCODE).")
        _authorised = True

    pending = list_pending_hitl() if _authorised else []

    if _authorised and not pending:
        st.success("No refunds currently pending supervisor approval.")
    for req in pending:
        with st.container(border=True):
            col1, col2, col3 = st.columns([3, 1, 1])
            with col1:
                st.write(
                    f"**{req['request_id']}** — order `{req['order_id']}` — "
                    f"customer `{req['user_id']}` — **${req['requested_amount']:.2f}** — "
                    f"reason: {req['reason']}"
                )
            with col2:
                if st.button("✅ Approve", key=f"approve-{req['request_id']}"):
                    res = resolve_hitl(req["request_id"], approve=True, supervisor_id="sup-demo-01")
                    emit_audit_event(str(uuid.uuid4()), "sup-demo-01", "hitl_decision",
                                     {"request_id": req["request_id"], "approve": True, "result": res.get("error", "ok")})
                    st.rerun()
            with col3:
                if st.button("❌ Deny", key=f"deny-{req['request_id']}"):
                    res = resolve_hitl(req["request_id"], approve=False, supervisor_id="sup-demo-01")
                    emit_audit_event(str(uuid.uuid4()), "sup-demo-01", "hitl_decision",
                                     {"request_id": req["request_id"], "approve": False, "result": res.get("error", "ok")})
                    st.rerun()

# ---------------------------------------------------------------------------
# Admin / audit view
# ---------------------------------------------------------------------------
with tab_admin:
    st.subheader("System Health & Audit Trail")
    st.write(f"**LLM circuit breaker state:** `{breaker_state()}`")
    st.write(f"**LLM_MODE:** `{os.getenv('LLM_MODE', 'mock')}`")

    st.write("**Recent audit events (Control #24 — OTel/SIEM audit trail):**")
    events = read_recent_events(limit=30)
    if not events:
        st.caption("No audit events yet — send a chat message first.")
    else:
        st.dataframe(events, use_container_width=True)
