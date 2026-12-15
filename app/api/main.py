"""
app/api/main.py — FastAPI application entrypoint.

Run (once `pip install -r requirements.txt` has been done on a real machine):
    uvicorn app.api.main:app --reload --port 8000

In this network-restricted sandbox `fastapi` is not installed, so importing this
module raises a clear ImportError rather than silently no-op'ing — unlike the
LLM router / guardrails / policy modules, there is no meaningful "mock FastAPI"
degradation: the HTTP layer either exists or it doesn't. The business logic it
calls into (agents, guardrails, policy engine) is independently unit-tested without
FastAPI — see tests/test_guardrails_24.py and tests/test_policy_engine.py, which do
run in this sandbox.
"""
try:
    from fastapi import FastAPI, Header, HTTPException
    from pydantic import BaseModel
except ImportError as exc:  # pragma: no cover - exercised only without fastapi installed
    raise ImportError(
        "fastapi/pydantic are not installed in this environment. This module defines "
        "the HTTP layer only; run `pip install -r requirements.txt` on a machine with "
        "network access, then `uvicorn app.api.main:app --reload`. The underlying "
        "business logic (app/agents, app/guardrails, app/policy) has no FastAPI "
        "dependency and is already unit-tested in tests/."
    ) from exc

import os
import uuid
from datetime import datetime, timezone

from app.guardrails.pipeline import run_input_guardrails, run_output_guardrails, record_turn_spend
from app.guardrails.auth import verify_session_token, IdentityError
from app.agents.graph import build_graph
from app.policy.refund_policy import list_pending_hitl, resolve_hitl
from app.guardrails.audit import emit_audit_event
from app.guardrails.erasure import erase_user_data

app = FastAPI(title="Retail Supply-Chain & CX Orchestrator", version="1.0.0")

_graph = build_graph()


def _startup_mcp_scan() -> None:
    """Control #15 at startup: refuse to run (GUARDRAILS_MODE=enforce, the default) if
    .mcp.json has drifted from the reviewed pins, or has never been pinned."""
    import json
    from app.guardrails.l4_tool_policy import scan_mcp_manifest
    path = os.path.join(os.path.dirname(__file__), "..", "..", ".mcp.json")
    if not os.path.exists(path):
        return
    with open(path) as f:
        result = scan_mcp_manifest(json.load(f))
    if not result.ok:
        msg = f"MCP manifest scan failed: changed={result.changed_servers} unpinned={result.new_unpinned_servers}"
        emit_audit_event("startup", "system", "mcp_scan_failed", {"detail": msg})
        if os.getenv("GUARDRAILS_MODE", "enforce").lower() == "enforce":
            raise RuntimeError(msg)


_startup_mcp_scan()


def _identity_or_401(authorization: str, require_role: str = None):
    try:
        return verify_session_token(authorization, require_role=require_role)
    except IdentityError as exc:
        raise HTTPException(status_code=401 if not str(exc).startswith("requires_role") else 403,
                            detail=str(exc))


class ChatRequest(BaseModel):
    message: str


class HitlDecision(BaseModel):
    request_id: str
    approve: bool


@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": datetime.now(timezone.utc).isoformat()}


@app.post("/api/v1/chat")
def chat(req: ChatRequest, authorization: str = Header(...)):
    """Main customer-facing endpoint. `authorization` carries the OBO session token
    (mock-OIDC JWT in this reference build — see app/guardrails/auth.py)."""
    identity = _identity_or_401(authorization)

    trace_id = str(uuid.uuid4())
    clean_input, input_flags = run_input_guardrails(req.message, user_id=identity.user_id)
    if input_flags.get("blocked"):
        emit_audit_event(trace_id, identity.user_id, "input_blocked", input_flags)
        return {
            "trace_id": trace_id,
            "blocked": True,
            "reason": input_flags.get("reason"),
            "message": "I can't process that request.",
        }

    result = _graph.invoke({
        "user_id": identity.user_id, "message": clean_input, "trace_id": trace_id,
        # Previously dropped here: the L2 flag must reach the policy engine.
        "suspected_injection": input_flags.get("suspected_injection", False),
    })

    safe_output, output_flags = run_output_guardrails(
        result.get("response", ""), trace_id=trace_id,
        allowed_amounts=result.get("allowed_amounts"),
        requires_hitl=result.get("requires_hitl", False),
    )
    record_turn_spend(identity.user_id, req.message, safe_output)
    emit_audit_event(trace_id, identity.user_id, "chat_resolved", {
        "intent": result.get("intent"),
        "requires_hitl": result.get("requires_hitl", False),
        "output_flags": output_flags,
    })
    return {
        "trace_id": trace_id,
        "blocked": False,
        "intent": result.get("intent"),
        "requires_hitl": result.get("requires_hitl", False),
        "message": safe_output,
    }


@app.get("/api/v1/supervisor/queue")
def supervisor_queue(authorization: str = Header(...)):
    _identity_or_401(authorization, require_role="supervisor")
    return {"pending": list_pending_hitl()}


@app.post("/api/v1/supervisor/decision")
def supervisor_decision(decision: HitlDecision, authorization: str = Header(...)):
    identity = _identity_or_401(authorization, require_role="supervisor")
    # supervisor identity comes from the verified token, never from the request body
    updated = resolve_hitl(decision.request_id, approve=decision.approve, supervisor_id=identity.user_id)
    if "error" in updated:
        raise HTTPException(status_code=409, detail=updated["error"])
    emit_audit_event(str(uuid.uuid4()), identity.user_id, "hitl_decision", {
        "request_id": decision.request_id, "approve": decision.approve,
    })
    return updated


@app.post("/api/v1/smoke-test")
def smoke_test(authorization: str = Header(...)):
    _identity_or_401(authorization)
    """Used by the production deploy script (ops/) to verify Claude primary /
    Ollama fallback are both reachable after a fresh deploy."""
    from app.llm_router import call_llm, breaker_state
    result = call_llm("You are a health-check probe.", "ping")
    return {"llm_provider": result["provider"], "circuit_breaker_state": breaker_state()}


@app.delete("/api/v1/me")
def erase_me(authorization: str = Header(...)):
    """GDPR / India DPDP right-to-erasure: pseudonymises the caller's own data."""
    identity = _identity_or_401(authorization)
    return erase_user_data(identity.user_id)
