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

from app.guardrails.pipeline import run_input_guardrails, run_output_guardrails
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

# ---------------------------------------------------------------------------
# Presentation layer only (CSS + static header). No business logic lives here.
# ---------------------------------------------------------------------------
_CSS = "<style>" + open(os.path.join(os.path.dirname(__file__), "styles.css"), encoding="utf-8").read() + "</style>"
st.markdown(_CSS, unsafe_allow_html=True)
st.markdown(
    """
    <div class="cx-hero">
      <div style="display:flex;gap:.9rem;align-items:center;">
        <div class="cx-logo"><span class="material-symbols-outlined">shopping_bag</span></div>
        <div><h1>Strativity CX Orchestrator</h1>
        <p>AI-assisted order support · guardrailed · human-in-the-loop for high-value refunds</p></div>
      </div>
      <span class="cx-pill"><span class="cx-dot"></span><span class="material-symbols-outlined" style="font-size:1rem">lock</span>Secure session</span>
    </div>
    """,
    unsafe_allow_html=True,
)

tab_customer, tab_supervisor, tab_admin = st.tabs(
    [":material/chat: Customer Chat", ":material/verified_user: Supervisor HITL Queue", ":material/monitoring: Admin / Audit"]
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

    _AVATARS = {"user": ":material/person:", "assistant": ":material/smart_toy:"}

    if not st.session_state.chat_history:
        st.markdown(
            """
            <div class="cx-empty">
              <div class="big"><span class="material-symbols-outlined" style="font-size:2.6rem;color:#6366f1">waving_hand</span></div>
              <h3>How can we help today?</h3>
              <p>Ask about an order, start a return, or check stock. Try one of these:</p>
              <span class="cx-chip"><span class="material-symbols-outlined">package_2</span>Where is my order?</span>
              <span class="cx-chip"><span class="material-symbols-outlined">assignment_return</span>I'd like to return an item</span>
              <span class="cx-chip"><span class="material-symbols-outlined">inventory_2</span>Is this item in stock?</span>
            </div>
            """,
            unsafe_allow_html=True,
        )

    def _role_marker(role):
        # Invisible hook so CSS can align user bubbles right / assistant left.
        st.markdown(f'<span class="{"cx-u" if role == "user" else "cx-a"}"></span>',
                    unsafe_allow_html=True)

    for turn in st.session_state.chat_history:
        with st.chat_message(turn["role"], avatar=_AVATARS.get(turn["role"])):
            _role_marker(turn["role"])
            st.write(turn["content"])

    user_message = st.chat_input("Ask about an order, a return, or stock availability...")

    if user_message:
        with st.chat_message("user", avatar=_AVATARS["user"]):
            _role_marker("user")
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
            )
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

        with st.chat_message("assistant", avatar=_AVATARS["assistant"]):
            _role_marker("assistant")
            st.write(reply)
        st.session_state.chat_history.append({"role": "assistant", "content": reply})

# ---------------------------------------------------------------------------
# Supervisor HITL queue
# ---------------------------------------------------------------------------
with tab_supervisor:
    st.subheader("Supervisor HITL Queue — refunds over $50")
    pending = list_pending_hitl()

    if not pending:
        st.success("No refunds currently pending supervisor approval.")
    else:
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
                    if st.button(":material/check_circle: Approve", key=f"approve-{req['request_id']}"):
                        resolve_hitl(req["request_id"], approve=True, supervisor_id="sup-demo-01")
                        st.rerun()
                with col3:
                    if st.button(":material/cancel: Deny", key=f"deny-{req['request_id']}"):
                        resolve_hitl(req["request_id"], approve=False, supervisor_id="sup-demo-01")
                        st.rerun()

# ---------------------------------------------------------------------------
# Admin / audit view
# ---------------------------------------------------------------------------
with tab_admin:
    st.subheader("System Health & Audit Trail")
    m1, m2 = st.columns(2)
    m1.metric("LLM circuit breaker", str(breaker_state()))
    m2.metric("LLM mode", os.getenv("LLM_MODE", "mock"))

    st.write("**Recent audit events (Control #24 — OTel/SIEM audit trail):**")
    events = read_recent_events(limit=30)
    if not events:
        st.caption("No audit events yet — send a chat message first.")
    else:
        st.dataframe(events, use_container_width=True)
