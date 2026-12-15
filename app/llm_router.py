"""
app/llm_router.py — Claude-primary / Ollama-fallback LLM router with a circuit
breaker, per the capstone spec (Section 2, "LLM Router Pattern").

Every LLM call in this codebase MUST go through `call_llm()` here. No other module
imports the Anthropic SDK or calls an Ollama endpoint directly (CLAUDE.md rule 6).

Execution modes (LLM_MODE env var):
  - "mock" (default): deterministic, offline, zero-dependency responses. This is what
    runs in this sandbox (no network, no Anthropic/Ollama installed) and in CI unit
    tests. Lets the full pipeline be exercised end-to-end without any external calls.
  - "live": calls the real Anthropic API, falling back to a local Ollama daemon on
    error/timeout/429/5xx. Requires `anthropic` and `httpx` installed, and
    ANTHROPIC_API_KEY set.

The circuit breaker logic (half-open/open/closed state, failure threshold) runs
identically in both modes, so its behavior is unit-testable without live credentials.
"""
from __future__ import annotations

import os
import threading
import time
import json
import logging
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger("llm_router")

# --- graceful optional imports -------------------------------------------------
try:
    from anthropic import Anthropic  # type: ignore
    _HAS_ANTHROPIC = True
except ImportError:
    _HAS_ANTHROPIC = False

try:
    import httpx  # type: ignore
    _HAS_HTTPX = True
except ImportError:
    _HAS_HTTPX = False

from app.guardrails.l5_sandbox import check_egress_allowed, EgressBlockedError

PRIMARY_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-5")
FALLBACK_MODEL = os.getenv("OLLAMA_MODEL", "llama3.1:8b")
OLLAMA_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/api/chat")

# Set this to point the primary call at an internal LLM gateway/proxy instead of
# Anthropic's own endpoint (e.g. a company-run proxy that fronts Claude). Leave
# unset to use the Anthropic SDK's own default (api.anthropic.com). Whatever host
# this resolves to MUST also be listed in EXTRA_EGRESS_ALLOWLIST
# (app/guardrails/l5_sandbox.py), or Control #17 will correctly refuse to call it.
ANTHROPIC_BASE_URL = os.getenv("ANTHROPIC_BASE_URL", "").strip().rstrip("/") or None

# NOTE on model naming: the original capstone brief writes the primary model as the
# literal string "claude-haiku-4-5 / claude-sonnet-4-5" (a human-readable either/or,
# not a real API model string). We read a single concrete model id from
# ANTHROPIC_MODEL so the code actually compiles and runs; default is the brief's
# sonnet variant. Swap to whatever your current Anthropic account has access to.


class CircuitBreakerOpenError(Exception):
    """Raised when the breaker is OPEN and short-circuiting calls to the primary."""


@dataclass
class CircuitBreaker:
    """A minimal, dependency-free circuit breaker.

    States: CLOSED (normal) -> OPEN (primary disabled, route to fallback) ->
    HALF_OPEN (after cooldown, allow one trial call) -> CLOSED or back to OPEN.
    """
    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    _state: str = field(default="CLOSED", init=False)
    _failure_count: int = field(default=0, init=False)
    _opened_at: Optional[float] = field(default=None, init=False)
    _trial_in_flight: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def state(self) -> str:
        if self._state == "OPEN" and self._opened_at is not None:
            if time.monotonic() - self._opened_at >= self.cooldown_seconds:
                self._state = "HALF_OPEN"
        return self._state

    def record_success(self) -> None:
        with self._lock:
            self._failure_count = 0
            self._state = "CLOSED"
            self._opened_at = None
            self._trial_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            self._trial_in_flight = False
            if self._failure_count >= self.failure_threshold:
                self._state = "OPEN"
                self._opened_at = time.monotonic()

    def release_trial(self) -> None:
        """Free the half-open trial slot without counting a failure."""
        with self._lock:
            self._trial_in_flight = False

    def allow_primary_call(self) -> bool:
        """CLOSED: always. OPEN: never. HALF_OPEN: exactly ONE trial call at a time —
        concurrent callers are routed to the fallback until the trial resolves."""
        with self._lock:
            state = self.state
            if state == "CLOSED":
                return True
            if state == "HALF_OPEN" and not self._trial_in_flight:
                self._trial_in_flight = True
                return True
            return False


# Module-level breaker so state persists across calls within a process, mirroring
# how this would run as a long-lived FastAPI service.
_breaker = CircuitBreaker(
    failure_threshold=int(os.getenv("CIRCUIT_BREAKER_FAILURE_THRESHOLD", "3")),
    cooldown_seconds=float(os.getenv("CIRCUIT_BREAKER_COOLDOWN_SECONDS", "30")),
)


def _mock_response(system_prompt: str, user_prompt: str) -> str:
    """Deterministic canned response used in LLM_MODE=mock.

    Intentionally simple keyword logic so the surrounding pipeline (intent routing,
    guardrails, policy engine) can be fully exercised and unit-tested without a real
    model. This is NOT meant to simulate model quality — only to give every
    downstream module a realistic, consistently-shaped string to parse.
    """
    text = user_prompt.lower()
    if any(k in text for k in ("where is my order", "wismo", "track", "shipment", "delayed")):
        return (
            "I can see your order's shipment status. Based on the current tracking "
            "information, here is an update on where things stand."
        )
    if any(k in text for k in ("refund", "return", "money back", "replace")):
        return (
            "I understand this item didn't work out. Let me check your order against "
            "our return policy and the applicable refund amount."
        )
    if any(k in text for k in ("out of stock", "unavailable", "inventory")):
        return (
            "That item appears to be out of stock at your home warehouse. Let me check "
            "nearby warehouses for a substitute with available stock."
        )
    return (
        "I can help with order tracking, inventory availability, and returns/refunds. "
        "Could you share your order ID or describe what you need help with?"
    )


def call_llm(system_prompt: str, user_prompt: str, max_tokens: int = 1200,
             timeout: Optional[float] = None, allow_fallback: bool = True) -> dict:
    """Primary entry point. Returns a dict:

    {
      "provider": "claude" | "ollama_fallback" | "mock",
      "model": <model id>,
      "text": <response text>,
      "fallback_reason": <str, only present when provider == "ollama_fallback">,
    }

    `timeout` overrides the primary-call timeout (used by latency-sensitive guardrail
    classifiers). `allow_fallback=False` skips Ollama/mock and returns
    {"provider": "unavailable", "text": ""} when the primary can't answer in time —
    the caller decides whether to fail open or closed. A short-timeout failure is NOT
    counted against the circuit breaker (a slow classifier must not trip it for the
    main resolution path).
    """
    mode = os.getenv("LLM_MODE", "mock").lower()

    if mode == "mock" or not (_HAS_ANTHROPIC and _HAS_HTTPX):
        if mode == "live":
            logger.warning(
                "LLM_MODE=live but anthropic/httpx not installed; falling back to mock. "
                "Install requirements.txt to enable live calls."
            )
        return {"provider": "mock", "model": "mock-llm-v1", "text": _mock_response(system_prompt, user_prompt)}

    # --- live mode ---
    if _breaker.allow_primary_call():
        try:
            target_url = ANTHROPIC_BASE_URL or "https://api.anthropic.com"
            check_egress_allowed(target_url)  # Control #17 — raises EgressBlockedError if not allowlisted

            # max_retries=0: the breaker + Ollama fallback own retry policy; SDK retries would
            # silently multiply worst-case latency (20s x 3) and defeat the <2s target.
            client_kwargs = {"api_key": os.environ["ANTHROPIC_API_KEY"], "timeout": timeout or float(os.getenv("LLM_TIMEOUT_SECONDS", "20")), "max_retries": 0}
            if ANTHROPIC_BASE_URL:
                client_kwargs["base_url"] = ANTHROPIC_BASE_URL
            client = Anthropic(**client_kwargs)
            resp = client.messages.create(
                model=PRIMARY_MODEL,
                max_tokens=max_tokens,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
            )
            _breaker.record_success()
            return {"provider": "claude", "model": PRIMARY_MODEL, "text": resp.content[0].text}
        except Exception as exc:  # circuit breaker fallback to local Ollama
            if timeout is None:
                _breaker.record_failure()
            else:
                _breaker.release_trial()
            logger.warning("Primary Claude call failed (%s); routing to Ollama fallback.", exc)
            if not allow_fallback:
                return {"provider": "unavailable", "model": PRIMARY_MODEL, "text": "",
                        "fallback_reason": str(exc)}
            return _call_ollama_fallback(system_prompt, user_prompt, reason=str(exc))
    else:
        logger.info("Circuit breaker OPEN; routing directly to Ollama fallback.")
        if not allow_fallback:
            return {"provider": "unavailable", "model": PRIMARY_MODEL, "text": "",
                    "fallback_reason": "circuit_breaker_open"}
        return _call_ollama_fallback(system_prompt, user_prompt, reason="circuit_breaker_open")


def _call_ollama_fallback(system_prompt: str, user_prompt: str, reason: str) -> dict:
    payload = {
        "model": FALLBACK_MODEL,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        check_egress_allowed(OLLAMA_URL)  # Control #17 applies to the fallback path too
        r = httpx.post(OLLAMA_URL, json=payload, timeout=30.0)
        r.raise_for_status()
        return {
            "provider": "ollama_fallback",
            "model": FALLBACK_MODEL,
            "fallback_reason": reason,
            "text": r.json()["message"]["content"],
        }
    except Exception as ollama_exc:
        logger.error("Ollama fallback also failed (%s); using mock as last resort.", ollama_exc)
        return {
            "provider": "mock",
            "model": "mock-llm-v1",
            "fallback_reason": f"primary_failed={reason}; ollama_failed={ollama_exc}",
            "text": _mock_response(system_prompt, user_prompt),
        }


def breaker_state() -> str:
    """Exposed for health checks / the Streamlit admin view."""
    return _breaker.state


if __name__ == "__main__":
    # Quick manual smoke test: `python3 app/llm_router.py`
    result = call_llm(
        system_prompt="You are a retail CX assistant.",
        user_prompt="Where is my order ORD-1002?",
    )
    print(json.dumps(result, indent=2))
