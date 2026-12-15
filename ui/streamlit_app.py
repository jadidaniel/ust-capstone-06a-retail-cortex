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
import html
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
from app.agents.tools import list_orders_tool
from app.guardrails.l4_tool_policy import gated_tool_call

st.set_page_config(page_title="Strativity Retail CX Orchestrator", layout="wide")

DEMO_CUSTOMERS = {
    "cust-001": "Jordan Ellis",
    "cust-002": "Priya Menon",
    "cust-003": "Marcus Webb",
    "cust-004": "Aiko Tanaka",
    "cust-005": "Sofia Reyes",
}

# Demo-only login. There is NO real authentication backend: any known customer ID plus
# this shared demo password signs in. Override with DEMO_LOGIN_PASSWORD if desired.
DEMO_PASSWORD = os.getenv("DEMO_LOGIN_PASSWORD", "admin123")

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

# ---------------------------------------------------------------------------
# Login gate. Nothing below runs until a customer is signed in.
# ---------------------------------------------------------------------------
if "auth_user" not in st.session_state:
    st.session_state.auth_user = None

if st.session_state.auth_user is None:
    _l, _mid, _r = st.columns([1, 1.4, 1])
    with _mid:
        st.markdown(
            """
            <div class="cx-login-head">
              <span class="material-symbols-outlined">account_circle</span>
              <h2>Welcome back</h2>
              <p>Sign in to chat with Strativity support</p>
            </div>
            """,
            unsafe_allow_html=True,
        )
        with st.form("login_form"):
            _uid = st.text_input("User ID", placeholder="e.g. cust-001")
            _pwd = st.text_input("Password", type="password", placeholder="Enter your password")
            _go = st.form_submit_button(":material/login: Sign in", width="stretch")
        if _go:
            _uid = _uid.strip().lower()
            if _uid in DEMO_CUSTOMERS and hmac.compare_digest(_pwd, DEMO_PASSWORD):
                st.session_state.auth_user = _uid
                st.session_state.chat_history = []
                st.rerun()
            else:
                st.error("Invalid user ID or password.")
        st.caption("Demo accounts: " + ", ".join(DEMO_CUSTOMERS.keys()))
    st.stop()

tab_customer, tab_orders, tab_supervisor, tab_admin = st.tabs(
    [":material/chat: Customer Chat", ":material/receipt_long: My Orders", ":material/verified_user: Supervisor HITL Queue", ":material/monitoring: Admin / Audit"]
)

# ---------------------------------------------------------------------------
# Customer chat
# ---------------------------------------------------------------------------
with tab_customer:
    st.subheader("Customer Chat")
    selected_user_id = st.session_state.auth_user
    _who, _out = st.columns([4, 1])
    with _who:
        st.markdown(
            f'<span class="cx-user-badge"><span class="material-symbols-outlined">person</span>'
            f'{html.escape(DEMO_CUSTOMERS[selected_user_id])} ({html.escape(selected_user_id)})</span>',
            unsafe_allow_html=True,
        )
    with _out:
        if st.button(":material/logout: Sign out", width="stretch"):
            st.session_state.auth_user = None
            st.session_state.chat_history = []
            st.rerun()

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
# My Orders (read-only, OBO-scoped through the L4 gate)
# ---------------------------------------------------------------------------
with tab_orders:
    st.subheader("My Orders")
    _uid = st.session_state.auth_user
    _orders_trace = str(uuid.uuid4())
    _orders = gated_tool_call(_orders_trace, _uid, _uid, list_orders_tool, user_id=_uid)
    emit_audit_event(_orders_trace, _uid, "orders_listed", {"count": len(_orders)})

    if not _orders:
        st.info("You don't have any orders yet.")
    else:
        _o1, _o2 = st.columns(2)
        _o1.metric("Total orders", len(_orders))
        _o2.metric("Total spend", f"${sum(o['price'] for o in _orders):,.2f}")

        _STATUS_CLASS = {"delivered": "ok", "shipped": "info", "delayed": "warn",
                         "cancelled": "bad", "canceled": "bad"}
        for _o in _orders:
            _cls = _STATUS_CLASS.get(str(_o["status"]).lower(), "info")
            with st.container(border=True):
                _c1, _c2, _c3 = st.columns([4, 2, 1.4])
                with _c1:
                    st.markdown(
                        f'<div class="cx-order-item">{html.escape(str(_o["item"]))}</div>'
                        f'<div class="cx-order-meta">{html.escape(str(_o["order_id"]))} · '
                        f'{html.escape(str(_o["sku"]))}</div>',
                        unsafe_allow_html=True,
                    )
                with _c2:
                    st.markdown(
                        f'<div class="cx-order-meta">Ordered</div>'
                        f'<div>{html.escape(str(_o["order_date"]))}</div>',
                        unsafe_allow_html=True,
                    )
                with _c3:
                    st.markdown(
                        f'<span class="cx-badge cx-{_cls}">{html.escape(str(_o["status"]))}</span>'
                        f'<div class="cx-order-price">${_o["price"]:,.2f}</div>',
                        unsafe_allow_html=True,
                    )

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
        st.dataframe(events, width="stretch")
