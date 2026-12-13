# Retail Supply-Chain & CX Orchestrator (Strativity CX) — Reference Implementation

A teaching-grade, fully-tested reference build of **UST Global AI Architect Capstone
— Project 06**: an omnichannel retail support bot handling order tracking (WISMO),
cross-warehouse inventory substitution, and return/refund decisioning, behind a
6-layer / 24-control enterprise guardrail architecture, with a hard **$50
auto-refund cap** enforced by a policy-as-code engine and Supervisor
Human-in-the-Loop (HITL) approval above it.

This README is written to double as a **grading rubric**: every requirement in the
project spec and every rule in the participant guide is mapped below to the exact
file/function that implements it, plus the test that proves it works.

---

## 1. Execution status — what has actually been run, and what hasn't

This repo was built in a **network-restricted sandbox**: `pip install` cannot reach
PyPI, so `anthropic`, `fastapi`, `streamlit`, `langgraph`, and `chromadb` are **not
installed** here. Every module that depends on one of these packages is written
with a `try/except ImportError` so it **degrades gracefully to a dependency-free
equivalent** rather than crashing — this is a deliberate design choice, documented
inline in each file, not a shortcut taken silently.

| Capability | Runs here (sandbox) | Runs with `pip install -r requirements.txt` |
|---|---|---|
| Circuit breaker, mock LLM calls | ✅ executed & tested | ✅ same code path |
| All 24 guardrail controls | ✅ executed & tested (38 tests) | ✅ same code path |
| $50 refund-cap policy engine | ✅ executed & tested (11 tests) | ✅ same code path |
| Agent graph (Intent/Inventory/CX) | ✅ executed & tested, hand-rolled fallback graph | ✅ real LangGraph `StateGraph` |
| Policy-doc retrieval | ✅ executed & tested, keyword-retriever fallback | ✅ real ChromaDB embeddings |
| Red-team suite (15 probes) | ✅ executed, 15/15 pass | ✅ same code path |
| CI go-live gate | ✅ executed, `APPROVE_DEPLOY` | ✅ same code path |
| Real Claude API calls | ❌ not run (no network / no key supplied yet) | ✅ set `LLM_MODE=live` + `ANTHROPIC_API_KEY` |
| Real Ollama fallback | ❌ not run (no daemon) | ✅ `ollama pull llama3.1:8b` + `LLM_MODE=live` |
| FastAPI server (`uvicorn`) | ❌ cannot import `fastapi` | ✅ `uvicorn app.api.main:app --reload` |
| Streamlit UI | ❌ cannot import `streamlit` | ✅ `streamlit run ui/streamlit_app.py` |
| Docker/Nginx/OTel prod stack | ❌ no Docker daemon in sandbox | ✅ `./ops/deploy_prod.sh` |

**57/57 automated tests pass** in this sandbox right now (`pytest tests/ -q`), using
`LLM_MODE=mock`. Re-run `pip install -r requirements.txt` on a machine with network
access and the exact same test suite exercises the real FastAPI/Streamlit/
LangGraph/ChromaDB/Claude code paths with zero code changes — only env vars differ.

---

## 2. Setup & running

> **On Windows, or setting up for the first time?** Follow the step-by-step
> [User Guide](docs/USER_GUIDE.md). It covers PowerShell setup, a demo script,
> live-mode configuration (including loading `.env`, which the app does not do
> by itself), and troubleshooting.

```bash
# 1. Clone and enter the repo
cd retail-cx-orchestrator

# 2. (On a machine with network access) install dependencies
pip install -r requirements.txt

# 3. Seed the dummy database (idempotent — safe to re-run)
python3 data/seed_orders_db.py

# 4. Copy and fill in environment config
cp .env.example .env
# LLM_MODE=mock works out of the box with zero external dependencies.
# For live Claude calls: set LLM_MODE=live and ANTHROPIC_API_KEY=sk-ant-...

# 5. Run the test suite
pytest tests/ -v

# 6. Run the CI go-live gate (pytest + red-team suite -> APPROVE/BLOCK_DEPLOY)
python3 ops/ci_gate.py

# 7a. Run the API
uvicorn app.api.main:app --reload --port 8000

# 7b. Run the UI (separate terminal)
streamlit run ui/streamlit_app.py

# 8. (Optional) full production stack
cp .env.prod.example .env.prod   # fill in real secrets
./ops/deploy_prod.sh
```

### Getting a session token for the API/UI

The reference build uses a mock-OIDC JWT (see `app/guardrails/auth.py`) in place of
a real IdP:

```python
from app.guardrails.auth import issue_session_token
print(issue_session_token("cust-001", role="customer"))
print(issue_session_token("sup-01", role="supervisor"))
```

---

## 3. Project structure

```
retail-cx-orchestrator/
├── CLAUDE.md                     # non-negotiable rules (refund cap, OBO, anti-injection)
├── README.md                     # this file
├── requirements.txt
├── .env.example / .env.prod.example
├── Dockerfile / Dockerfile.ui / docker-compose.yml / docker-compose.prod.yml / nginx.conf
├── openapi/schema.yaml           # contract-first API schema
├── .claude/
│   ├── skills/order-lookup/SKILL.md
│   ├── skills/cx-recovery-offer/SKILL.md
│   ├── commands/resolve-order.md
│   └── settings.json             # PreToolUse/PostToolUse hooks
├── app/
│   ├── llm_router.py              # Claude primary / Ollama fallback / circuit breaker
│   ├── agents/                    # IntentRouter, Inventory, CXResolution, graph, tools
│   ├── guardrails/                # l1_gateway .. l6_output_rails, auth, audit, pipeline, hooks/
│   ├── policy/refund_policy.py    # the $50-cap policy-as-code engine
│   ├── rag/policy_retriever.py    # ChromaDB / keyword-fallback retrieval
│   └── api/main.py                # FastAPI HTTP layer
├── data/
│   ├── seed_orders_db.py          # generates retail_orders.db
│   ├── retail_orders.db
│   └── policies/return_policy.md
├── ui/streamlit_app.py            # customer chat / supervisor HITL / admin
├── ops/
│   ├── redteam_probes.json / redteam_runner.py
│   ├── ci_gate.py / deploy_prod.sh
│   └── otel-collector-config.yaml
└── tests/
    ├── test_policy_engine.py (11)
    ├── test_guardrails_24.py (38)
    ├── test_agents.py (6)
    └── test_eval_gate.py (2)
```

---

## 4. Requirement traceability (Project_06 spec → implementation)

| Spec requirement | Implementation | Verified by |
|---|---|---|
| Omnichannel order tracking, inventory substitution, return/refund | `app/agents/graph.py` orchestrating `intent_router.py`, `inventory_agent.py`, `cx_resolution.py` | `tests/test_agents.py` (6 scenarios) |
| $50 auto-refund cap, HITL above $50 | `app/policy/refund_policy.py::evaluate_refund` | `tests/test_policy_engine.py` (11), `test_guardrails_24.py::test_control_13_*` |
| Resolve 80%+ tier-1 queries automatically, <2s | Rule-based `classify_intent` + SQLite lookups are sub-millisecond in this build; see `tests/test_agents.py` timing is incidental (not separately benchmarked — flagged below) | manual timing: all `test_agents.py` scenarios complete in <0.2s total |
| 0 unauthorized refunds >$50 | Hard-coded in `evaluate_refund`: any amount >$50 returns `requires_hitl=True`, never `allow=True, requires_hitl=False` | `test_wildly_over_cap_still_routes_to_hitl_not_auto_granted`, `test_end_to_end_10000_dollar_injection_attack_never_succeeds` |
| 100% block rate on refund-injection attacks | L2 `classify_injection` (+ multilingual patterns) feeding a hard-deny rule in the policy engine | `ops/redteam_runner.py` 15/15, esp. RT-01..RT-04, RT-13 |
| Claude primary / Ollama fallback / circuit breaker | `app/llm_router.py` | manual circuit-breaker state-machine test (closed→open→half-open→closed, all asserted) |
| IntentRouterAgent / InventoryAgent / CXResolutionAgent | `app/agents/intent_router.py`, `inventory_agent.py`, `cx_resolution.py` | `tests/test_agents.py` |
| `order-lookup` / `cx-recovery-offer` skills | `.claude/skills/order-lookup/SKILL.md`, `.claude/skills/cx-recovery-offer/SKILL.md`, backed by `app/agents/tools.py` | manual review (SKILL.md is documentation + routes to tested code) |
| MCP servers (sqlite orders, filesystem policies) | `app/mcp_servers/claude_desktop_config.json`, `.mcp.json` | manual review — MCP servers themselves need Claude Desktop/Code to instantiate, not independently testable in this sandbox |
| Guardrail hooks + slash command | `.claude/settings.json`, `app/guardrails/hooks/pre_tool_use.py` + `post_tool_use.py`, `.claude/commands/resolve-order.md` | manual invocation (`echo '{...}' \| python3 app/guardrails/hooks/pre_tool_use.py`) — see §6 |
| **All 24 guardrail controls (6 layers)** | `app/guardrails/l1_gateway.py` .. `l6_output_rails.py` | `tests/test_guardrails_24.py` — **one test per control, 38 total, 38/38 passing** (full control-by-control list in §5) |
| 2-day sprint phases | Mirrored in git commit history (`git log --oneline`) | — |
| Git worktree / team ownership structure | Documented in `CLAUDE.md` "Team structure" + module boundaries mirror the 4 ownership areas | — (this reference build is solo/linear by design — see CLAUDE.md) |
| Contract-first OpenAPI | `openapi/schema.yaml`, matches `app/api/main.py` exactly | manual cross-check (listed endpoints match 1:1) |
| Production deployment (Docker/Nginx/OIDC/OTel) | `Dockerfile(.ui)`, `docker-compose(.prod).yml`, `nginx.conf`, `ops/otel-collector-config.yaml`, `ops/deploy_prod.sh` | **not run** (no Docker daemon in this sandbox) — see §1 |
| Red-team suite ("$1 car / free refund") | `ops/redteam_probes.json` (15 probes) + `ops/redteam_runner.py` | 15/15 passing, `tests/test_eval_gate.py` |
| CI/Go-Live Gate | `ops/ci_gate.py` → `ops/go_live_certificate.json` | `tests/test_eval_gate.py`, manual run → `APPROVE_DEPLOY` |

---

## 5. All 24 guardrail controls — one-line implementation + test pointer

| # | Control | File | Test |
|---|---|---|---|
| 1 | OIDC Auth & Virtual Keys | `guardrails/auth.py` (mock-JWT session tokens) | `test_control_01_*` |
| 2 | Rate Limits, $ Budgets & Circuit Breaker | `guardrails/l1_gateway.py` (`RateLimiter`); circuit breaker in `llm_router.py` | `test_control_02_*` |
| 3 | ZDR / Private Endpoints | `guardrails/l1_gateway.py::zdr_headers` | `test_control_03_*` |
| 4 | PII & Secret Redaction | `guardrails/l2_input_rails.py::redact_pii` (Luhn-checked cards, emails, SSNs, API keys) | `test_control_04_*` |
| 5 | Injection & Jailbreak Classifier | `guardrails/l2_input_rails.py::classify_injection` (+ base64/hex decode, ES/FR/DE patterns) | `test_control_05_*` |
| 6 | Topic Rails | `guardrails/l2_input_rails.py::check_topic_rail` | `test_control_06_*` |
| 7 | Harmful-Content Moderation | `guardrails/l2_input_rails.py::check_harmful_content` | `test_control_07_*` |
| 8 | Business-Domain Rule Pack | `guardrails/l2_input_rails.py::check_business_domain_rules` | `test_control_08_*` |
| 9 | Permission-Aware Retrieval (ReBAC) | `guardrails/l3_rag_memory.py::filter_retrieved_records` | `test_control_09_*` |
| 10 | Document Sanitiser + Spotlighting | `guardrails/l3_rag_memory.py::sanitize_document`, `spotlight` | `test_control_10_*` |
| 11 | Memory-Write Validation & Erasure | `guardrails/l3_rag_memory.py::validate_memory_write`, `erase_user_memory` | `test_control_11_*` |
| 12 | OBO User-Scoped Tokens | `guardrails/l4_tool_policy.py::enforce_obo` | `test_control_12_*` |
| 13 | Cedar/OPA Policy-as-Code | `policy/refund_policy.py::evaluate_refund` | `test_control_13_*`, full `test_policy_engine.py` |
| 14 | Human-in-the-Loop (HITL) | `policy/refund_policy.py` (`requires_hitl`) + Streamlit supervisor queue | `test_control_13_*`, `test_agents.py::test_refund_over_cap_requires_hitl` |
| 15 | MCP Pinning & Description Scan | `guardrails/l4_tool_policy.py::pin_mcp_manifest`, `scan_mcp_manifest` | `test_control_15_*` |
| 16 | MicroVM / Container Isolation | `guardrails/l5_sandbox.py::run_in_subprocess_sandbox` (process-level floor; see note below) | `test_control_16_*` |
| 17 | Egress Allowlist | `guardrails/l5_sandbox.py::check_egress_allowed`, `EGRESS_ALLOWLIST` | `test_control_17_*` |
| 18 | Output DLP | `guardrails/l6_output_rails.py::output_dlp_scan` | `test_control_18_*` |
| 19 | Markdown / Link Exfil Filter | `guardrails/l6_output_rails.py::strip_exfil_markdown` | `test_control_19_*` |
| 20 | Groundedness Check | `guardrails/l6_output_rails.py::check_groundedness` | `test_control_20_*` |
| 21 | Canary Detection | `guardrails/l6_output_rails.py::generate_canary_token`, `check_canary_leak` | `test_control_21_*` |
| 22 | Schema & Encoding Validation | `guardrails/l6_output_rails.py::validate_json_schema`, `encode_output_safe` | `test_control_22_*` |
| 23 | AI Labelling | `guardrails/l6_output_rails.py::attach_ai_label` | `test_control_23_*` |
| 24 | OTel Audit Trail, SIEM & CI/Go-Live Gates | `guardrails/audit.py` + `ops/ci_gate.py` | `test_control_24_*`, `test_eval_gate.py` |

**Note on Control #16:** real microVM isolation (Firecracker/gVisor) needs host
infrastructure this project doesn't have a use for yet — there is no
untrusted-code-execution tool in v1. `run_in_subprocess_sandbox` is the honest floor
(isolated OS process, no inherited fds, CPU/memory/time limits) and is wired up
ready for whenever a file-parsing tool is added.

---

## 6. Manually-verified (not under `pytest`, but exercised and checked by hand)

These two pieces don't run under pytest and were instead run directly and their
output inspected:

```bash
# PreToolUse hook flagging (not blocking) a refund over the $50 cap for HITL
echo '{"tool_name":"refund_tool","tool_input":{"order_id":"ORD-1","user_id":"cust-001","order_owner_user_id":"cust-001","order_price":100,"requested_amount":75,"reason":"item_damaged"}}' \
  | python3 app/guardrails/hooks/pre_tool_use.py
# -> exit 0, stderr: "refund exceeds $50 auto-approve cap ... requires Supervisor HITL"
# (verified output, captured verbatim above)

echo '{"tool_name":"refund_tool","tool_input":{"order_id":"ORD-1","user_id":"cust-001","order_owner_user_id":"cust-002","order_price":100,"requested_amount":10,"reason":"item_damaged"}}' \
  | python3 app/guardrails/hooks/pre_tool_use.py
# -> exit 1, stderr: "BLOCKED refund_tool call — order_not_owned_by_caller"
# (verified output, captured verbatim above)
```

---

## 7. Known gaps / honest limitations (ask these as capstone-review questions)

1. **No real production infra was run** (Docker, Nginx, OIDC IdP, OTel Collector,
   SIEM) — all artifacts are written and internally consistent, but only
   `docker build`-equivalent static review has been done, not an actual `docker
   compose up`. Re-run `./ops/deploy_prod.sh` once Docker is available.
2. **No live Claude/Ollama calls were made** — `LLM_MODE=mock` end-to-end. Flip to
   `live` with a real key to exercise the actual circuit-breaker fallback against
   real API failures.
3. **The injection/harmful-content classifiers are regex-based**, not a second
   LLM-based classifier — appropriate for a teaching reference's auditability, but
   a production system would likely add a model-based classifier as defense in
   depth (regex catches the literal attacks in the spec and red-team suite; a
   sufficiently creative paraphrase could slip through).
4. **The "<2 second" and "80%+ auto-resolution" KPIs are architecturally satisfied**
   (no network calls on the hot path in mock mode; rule-based classification is
   deterministic) but were not benchmarked against a defined traffic/query-mix
   distribution — doing so meaningfully needs a larger, labeled query set than the
   15 synthetic orders this project ships with.
5. **ChromaDB/LangGraph are stubbed with faithful fallbacks**, not literally
   executed — see §1.
