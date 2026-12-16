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
    import altair as alt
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
from app.admin.customer_view import list_all_orders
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

# Staff accounts (demo-only, same shared password). Role decides which tabs are shown.
STAFF_USERS = {
    "admin": ("Administrator", "admin"),
    "supervisor": ("Supervisor", "supervisor"),
}

@st.cache_resource(show_spinner=False)
def _get_graph():
    return build_graph()


_graph = _get_graph()  # built once per server process, not on every rerun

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
    # Everything lives in one st.empty() slot so it can be wiped the instant the login
    # succeeds; otherwise the narrow login column lingers (stale) while the full app renders.
    _login_slot = st.empty()
    _l, _mid, _r = _login_slot.container().columns([1, 1.4, 1])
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
            _go = st.form_submit_button(":material/login: Sign in", use_container_width=True)
        if _go:
            _uid = _uid.strip().lower()
            if (_uid in DEMO_CUSTOMERS or _uid in STAFF_USERS) and hmac.compare_digest(_pwd, DEMO_PASSWORD):
                st.session_state.auth_user = _uid
                st.session_state.chat_history = []
                _login_slot.empty()
                st.rerun()
            else:
                st.error("Invalid user ID or password.", icon=":material/error:")
        st.caption("Demo accounts: " + ", ".join(list(DEMO_CUSTOMERS) + list(STAFF_USERS)))
    st.stop()

_role = STAFF_USERS[st.session_state.auth_user][1] if st.session_state.auth_user in STAFF_USERS else "customer"
_display_name = (STAFF_USERS.get(st.session_state.auth_user) or (DEMO_CUSTOMERS.get(st.session_state.auth_user),))[0]

# Signed-in header with logout, visible on every tab.
_who, _out = st.columns([5, 1])
with _who:
    st.markdown(
        f'<span class="cx-user-badge"><span class="material-symbols-outlined">person</span>'
        f'{html.escape(_display_name)} ({html.escape(st.session_state.auth_user)})</span>',
        unsafe_allow_html=True,
    )
with _out:
    if st.button(":material/logout: Log out", key="logout_btn", use_container_width=True):
        for _k in list(st.session_state.keys()):
            del st.session_state[_k]
        st.rerun()

_TAB_LABELS = {
    "customer": ":material/chat: Customer Chat",
    "orders": ":material/receipt_long: My Orders",
    "supervisor": ":material/verified_user: Supervisor HITL Queue",
    "admin": ":material/monitoring: Admin / Audit",
    "customers": ":material/groups: Customers",
}
# Role -> visible tabs. Enforced server-side: tab bodies never execute for other roles.
_ROLE_TABS = {
    "customer": ["customer", "orders"],
    "supervisor": ["supervisor"],
    "admin": ["supervisor", "customers", "admin"],
}
_role_tabs = _ROLE_TABS[_role]
_tabs = dict(zip(_role_tabs, st.tabs([_TAB_LABELS[k] for k in _role_tabs])))

# ---------------------------------------------------------------------------
# Customer chat
# ---------------------------------------------------------------------------
if "customer" in _tabs:
    with _tabs["customer"]:
        st.subheader(":material/chat: Customer Chat")
        selected_user_id = st.session_state.auth_user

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

            with st.chat_message("assistant", avatar=_AVATARS["assistant"]):
                _role_marker("assistant")
                st.write(reply)
            st.session_state.chat_history.append({"role": "assistant", "content": reply})

# ---------------------------------------------------------------------------
# My Orders (read-only, OBO-scoped through the L4 gate)
# ---------------------------------------------------------------------------
if "orders" in _tabs:
    with _tabs["orders"]:
        st.subheader(":material/receipt_long: My Orders")
        _uid = st.session_state.auth_user
        _orders_trace = str(uuid.uuid4())
        _orders = gated_tool_call(_orders_trace, _uid, _uid, list_orders_tool, user_id=_uid)
        emit_audit_event(_orders_trace, _uid, "orders_listed", {"count": len(_orders)})

        if not _orders:
            st.info("You don't have any orders yet.", icon=":material/inventory_2:")
        else:
            _o1, _o2 = st.columns(2)
            _o1.metric(":material/shopping_cart: Total orders", len(_orders))
            _o2.metric(":material/payments: Total spend", f"${sum(o['price'] for o in _orders):,.2f}")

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
if "supervisor" in _tabs:
    with _tabs["supervisor"]:
        st.subheader(":material/verified_user: Supervisor HITL Queue — refunds over $50")

        # Supervisor gate. In APP_ENV=prod a SUPERVISOR_PASSCODE is mandatory (fail closed);
        # in dev, if unset, the queue is open for classroom demos. In production, replace
        # with a real OIDC supervisor-role session (see app/guardrails/auth.py).
        _passcode = os.getenv("SUPERVISOR_PASSCODE", "")
        _is_prod = os.getenv("APP_ENV", "dev").lower() in ("prod", "production")
        _authorised = False
        if _passcode:
            entered = st.text_input(":material/key: Supervisor passcode", type="password", key="sup_pass")
            _authorised = bool(entered) and hmac.compare_digest(entered, _passcode)
            if entered and not _authorised:
                st.error("Incorrect passcode.", icon=":material/lock:")
        elif _is_prod:
            st.error("Supervisor access is disabled: SUPERVISOR_PASSCODE is not configured.", icon=":material/block:")
        else:
            st.warning("Dev mode: supervisor queue is unauthenticated (set SUPERVISOR_PASSCODE).", icon=":material/warning:")
            _authorised = True

        pending = list_pending_hitl() if _authorised else []

        if _authorised and not pending:
            st.success("No refunds currently pending supervisor approval.", icon=":material/task_alt:")
        # List view on tablet/desktop (one row per request); columns stack into cards on phones.
        _HITL_COLS = [2.2, 1.3, 1.3, 3, 2.4]
        if pending:
            with st.container(key="hitl-head"):
                _h = st.columns(_HITL_COLS, vertical_alignment="center")
                for _c, _t in zip(_h, ["Request", "Order", "Customer", "Reason", "Action"]):
                    _c.markdown(f'<span class="cx-order-meta">{_t}</span>', unsafe_allow_html=True)
        for req in pending:
            with st.container(border=True):
                c_id, c_ord, c_cus, c_rsn, c_act = st.columns(_HITL_COLS, vertical_alignment="center")
                c_id.markdown(
                    f'<span class="cx-lbl">Request</span>'
                    f'<span class="cx-req-id">{html.escape(str(req["request_id"]))}</span> '
                    f'<span class="cx-req-amt">${req["requested_amount"]:.2f}</span>',
                    unsafe_allow_html=True,
                )
                c_ord.markdown(f'<span class="cx-lbl">Order</span>{html.escape(str(req["order_id"]))}', unsafe_allow_html=True)
                c_cus.markdown(f'<span class="cx-lbl">Customer</span>{html.escape(str(req["user_id"]))}', unsafe_allow_html=True)
                c_rsn.markdown(f'<span class="cx-lbl">Reason</span>{html.escape(str(req["reason"]))}', unsafe_allow_html=True)
                with c_act:
                    with st.container(key=f"hitl-actions-{req['request_id']}"):
                        b1, b2 = st.columns(2)
                        with b1:
                            if st.button("Approve", key=f"approve-{req['request_id']}", icon=":material/check_circle:", type="primary", use_container_width=True):
                                res = resolve_hitl(req["request_id"], approve=True, supervisor_id=st.session_state.auth_user)
                                emit_audit_event(str(uuid.uuid4()), st.session_state.auth_user, "hitl_decision",
                                                 {"request_id": req["request_id"], "approve": True, "result": res.get("error", "ok")})
                                st.rerun()
                        with b2:
                            if st.button("Deny", key=f"deny-{req['request_id']}", icon=":material/cancel:", use_container_width=True):
                                res = resolve_hitl(req["request_id"], approve=False, supervisor_id=st.session_state.auth_user)
                                emit_audit_event(str(uuid.uuid4()), st.session_state.auth_user, "hitl_decision",
                                                 {"request_id": req["request_id"], "approve": False, "result": res.get("error", "ok")})
                                st.rerun()

# ---------------------------------------------------------------------------
# Admin / audit view
# ---------------------------------------------------------------------------
if "admin" in _tabs:
    with _tabs["admin"]:
        st.subheader(":material/monitoring: System Health & Audit Trail")
        m1, m2 = st.columns(2)
        m1.metric(":material/electrical_services: LLM circuit breaker", str(breaker_state()))
        m2.metric(":material/memory: LLM mode", os.getenv("LLM_MODE", "mock"))

        st.markdown(":material/history: **Recent audit events (Control #24 — OTel/SIEM audit trail):**")
        events = read_recent_events(limit=30)
        if not events:
            st.caption("No audit events yet — send a chat message first.")
        else:
            st.dataframe(events, use_container_width=True)

# ---------------------------------------------------------------------------
# Admin: all customers / orders (read-only, admin role only, audit-logged)
# ---------------------------------------------------------------------------
if "customers" in _tabs:
    with _tabs["customers"]:
        st.subheader(":material/groups: Customers & Orders")
        _all = list_all_orders(_role)
        emit_audit_event(str(uuid.uuid4()), st.session_state.auth_user, "admin_customers_viewed",
                         {"count": len(_all)})

        _f1, _f2, _f3, _f4 = st.columns([2, 2, 2, 3])
        _sel_cust = _f1.multiselect(":material/person: Customer", sorted({o["user_id"] for o in _all}))
        _sel_status = _f2.multiselect(":material/local_shipping: Order status", sorted({o["status"] for o in _all}))
        _sel_wh = _f3.multiselect(":material/warehouse: Warehouse", sorted({o["warehouse"] for o in _all}))
        _q = _f4.text_input(":material/search: Search order ID / item / SKU", placeholder="e.g. ORD-1001")

        _rows = [
            o for o in _all
            if (not _sel_cust or o["user_id"] in _sel_cust)
            and (not _sel_status or o["status"] in _sel_status)
            and (not _sel_wh or o["warehouse"] in _sel_wh)
            and (not _q or _q.lower() in f'{o["order_id"]} {o["item"]} {o["sku"]}'.lower())
        ]

        _m1, _m2, _m3 = st.columns(3)
        _m1.metric(":material/groups: Customers", len({o["user_id"] for o in _rows}))
        _m2.metric(":material/receipt_long: Orders", len(_rows))
        _m3.metric(":material/attach_money: Total value", f"${sum(o['price'] for o in _rows):,.2f}")

        # Material Design status colours (success / info / warning / neutral).
        _STATUS_SCALE = alt.Scale(
            domain=["Delivered", "Shipped", "Delayed", "Processing"],
            range=["#2e7d32", "#1976d2", "#ed6c02", "#9e9e9e"],
        )
        _view = st.selectbox(
            ":material/insights: Chart view",
            ["Bar chart", "Line graph", "Stacked bar", "Pie chart"],
            key="admin_chart_view",
        )
        if not _rows:
            st.info("No orders match the current filters.", icon=":material/filter_alt_off:")
        elif _view == "Bar chart":
            st.markdown(":material/bar_chart: **Orders by status**")
            _counts = {}
            for o in _rows:
                _counts[o["status"]] = _counts.get(o["status"], 0) + 1
            st.bar_chart(_counts, color="#1976d2")
        elif _view == "Line graph":
            st.markdown(":material/show_chart: **Orders per day**")
            _by_day = {}
            for o in _rows:
                _by_day[o["order_date"]] = _by_day.get(o["order_date"], 0) + 1
            _days = [{"Date": d, "Orders": n} for d, n in sorted(_by_day.items())]
            st.altair_chart(
                alt.Chart(alt.Data(values=_days)).mark_line(point=True, color="#1976d2").encode(
                    x=alt.X("Date:T"), y=alt.Y("Orders:Q", scale=alt.Scale(zero=True)),
                    tooltip=["Date:T", "Orders:Q"],
                ),
                use_container_width=True,
            )
        elif _view == "Stacked bar":
            st.markdown(":material/stacked_bar_chart: **Orders by customer, stacked by status**")
            _stack = {}
            for o in _rows:
                k = (o["user_id"], o["status"])
                _stack[k] = _stack.get(k, 0) + 1
            _data = [{"Customer": c, "Status": st_, "Orders": n} for (c, st_), n in _stack.items()]
            st.altair_chart(
                alt.Chart(alt.Data(values=_data)).mark_bar().encode(
                    x=alt.X("Customer:N"), y=alt.Y("Orders:Q", stack="zero"),
                    color=alt.Color("Status:N", scale=_STATUS_SCALE), tooltip=["Customer:N", "Status:N", "Orders:Q"],
                ),
                use_container_width=True,
            )
        else:
            st.markdown(":material/pie_chart: **Order status share**")
            _counts = {}
            for o in _rows:
                _counts[o["status"]] = _counts.get(o["status"], 0) + 1
            _data = [{"Status": k, "Orders": v} for k, v in _counts.items()]
            st.altair_chart(
                alt.Chart(alt.Data(values=_data)).mark_arc(innerRadius=0).encode(
                    theta=alt.Theta("Orders:Q"), color=alt.Color("Status:N", scale=_STATUS_SCALE),
                    tooltip=["Status:N", "Orders:Q"],
                ),
                use_container_width=True,
            )

        # Live filtering: Streamlit text inputs only commit on Enter/blur, so this
        # tiny script (same-origin iframe) fires Enter ~250 ms after each keystroke.
        import streamlit.components.v1 as _components
        _components.html("""<script>
        const doc = window.parent.document;
        const hook = () => {
          doc.querySelectorAll('input[type="text"]').forEach(el => {
            const ph = el.getAttribute('placeholder') || '';
            if (el.dataset.liveFilter || !(ph === 'Customer ID or name' || ph.startsWith('Search any column'))) return;
            el.dataset.liveFilter = '1';
            let t;
            el.addEventListener('input', () => {
              clearTimeout(t);
              t = setTimeout(() => {
                const o = {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true};
                el.dispatchEvent(new KeyboardEvent('keydown', o));
                el.dispatchEvent(new KeyboardEvent('keyup', o));
              }, 250);
            });
          });
        };
        hook();
        new MutationObserver(hook).observe(doc.body, {childList: true, subtree: true});
        </script>""", height=0)

        st.markdown(":material/group: **Per-customer summary**")
        _summary = {}
        for o in _rows:
            c = _summary.setdefault(o["user_id"], {
                "Customer ID": o["user_id"],
                "Name": DEMO_CUSTOMERS.get(o["user_id"], "—"),
                "Orders": 0, "Total spend": 0.0, "Delayed": 0, "Refund requests": 0,
            })
            c["Orders"] += 1
            c["Total spend"] += o["price"]
            c["Delayed"] += o["status"] == "Delayed"
            c["Refund requests"] += o["refund_status"] is not None
        _sq = st.text_input(":material/search: Search customers", placeholder="Customer ID or name",
                            key="admin_summary_search", label_visibility="collapsed")
        _sum_rows = [r for r in _summary.values()
                     if not _sq or _sq.lower() in f'{r["Customer ID"]} {r["Name"]}'.lower()]
        st.dataframe(_sum_rows, use_container_width=True, hide_index=True)

        st.markdown(":material/list_alt: **Orders**")
        _oq = st.text_input(":material/search: Search orders", placeholder="Search any column (order, customer, item, status, warehouse, date...)",
                            key="admin_orders_search", label_visibility="collapsed")
        _ord_rows = [r for r in _rows
                     if not _oq or _oq.lower() in " ".join(str(v) for v in r.values() if v is not None).lower()]
        st.caption(f"Showing {len(_ord_rows)} of {len(_rows)} orders")
        st.dataframe(_ord_rows, use_container_width=True, hide_index=True)
