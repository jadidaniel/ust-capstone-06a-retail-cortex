"""
app/guardrails/l1_gateway.py — L1 AI Gateway, Controls #1-#3:
  1. OIDC Auth & Virtual Keys   -> app/guardrails/auth.py (verify_session_token)
  2. Rate Limits, $ Budgets & Circuit Breaker -> rate/budget here; circuit breaker
     itself lives in app/llm_router.py (it needs to sit right next to the call site)
  3. ZDR / Private Endpoints
"""
from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass


# ---------------------------------------------------------------------------
# Control #2 — Rate Limits & $ Budgets
# ---------------------------------------------------------------------------

@dataclass
class RateLimiter:
    """Simple sliding-window RPM limiter + a running daily token-spend budget,
    per user_id. In-process dict for this reference build; swap for Redis in a
    real multi-instance deployment."""
    max_requests_per_minute: int = 20
    daily_token_budget: int = 200_000
    _windows: dict = None
    _token_spend: dict = None

    def __post_init__(self):
        self._windows = defaultdict(deque)
        self._token_spend = defaultdict(int)

    def check_rate_limit(self, user_id: str) -> bool:
        now = time.monotonic()
        window = self._windows[user_id]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.max_requests_per_minute:
            return False
        window.append(now)
        return True

    def record_token_spend(self, user_id: str, tokens: int) -> None:
        self._token_spend[user_id] += tokens

    def check_budget(self, user_id: str) -> bool:
        return self._token_spend[user_id] < self.daily_token_budget

    def reset_daily_budget(self) -> None:
        """Call from a scheduled job at midnight."""
        self._token_spend.clear()


_global_rate_limiter = RateLimiter(
    max_requests_per_minute=int(os.getenv("RATE_LIMIT_RPM", "20")),
    daily_token_budget=int(os.getenv("DAILY_TOKEN_BUDGET", "200000")),
)


# ---------------------------------------------------------------------------
# Session-level injection tracking — repeated attempts lock the user out
# ---------------------------------------------------------------------------

class InjectionTracker:
    """N flagged messages inside a window locks the user for a cooldown period, so an
    attacker can't iterate on payloads against the classifier one message at a time."""

    def __init__(self, max_flags: int = 3, window_seconds: float = 900.0, lock_seconds: float = 900.0):
        self.max_flags = max_flags
        self.window_seconds = window_seconds
        self.lock_seconds = lock_seconds
        self._flags = defaultdict(deque)
        self._locked_until = {}

    def record_flag(self, user_id: str) -> None:
        now = time.monotonic()
        q = self._flags[user_id]
        q.append(now)
        while q and now - q[0] > self.window_seconds:
            q.popleft()
        if len(q) >= self.max_flags:
            self._locked_until[user_id] = now + self.lock_seconds
            q.clear()

    def is_locked(self, user_id: str) -> bool:
        until = self._locked_until.get(user_id)
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._locked_until[user_id]
            return False
        return True


_injection_tracker = InjectionTracker(
    max_flags=int(os.getenv("INJECTION_LOCK_THRESHOLD", "3")),
    window_seconds=float(os.getenv("INJECTION_LOCK_WINDOW_SECONDS", "900")),
    lock_seconds=float(os.getenv("INJECTION_LOCK_SECONDS", "900")),
)


def record_injection_flag(user_id: str) -> None:
    _injection_tracker.record_flag(user_id)


def gateway_check(user_id: str) -> dict:
    if _injection_tracker.is_locked(user_id):
        return {"allowed": False, "rpm_ok": True, "budget_ok": True, "locked": True}
    rpm_ok = _global_rate_limiter.check_rate_limit(user_id)
    budget_ok = _global_rate_limiter.check_budget(user_id)
    return {"allowed": rpm_ok and budget_ok, "rpm_ok": rpm_ok, "budget_ok": budget_ok, "locked": False}


def record_spend(user_id: str, tokens: int) -> None:
    _global_rate_limiter.record_token_spend(user_id, tokens)


# ---------------------------------------------------------------------------
# Control #3 — ZDR / Private Endpoints
# ---------------------------------------------------------------------------

def zdr_headers() -> dict:
    """Placeholder for whatever request-level flag/header your Anthropic account's
    actual Zero Data Retention or custom data-handling agreement requires (this is
    an account/contract-level setting negotiated with Anthropic, not a documented
    public header — verify the exact mechanism in your account's Console/agreement
    before relying on this in a real deployment). The local Ollama fallback is
    private-by-construction (it never leaves the host), satisfying Control #3 for
    that path with no configuration needed."""
    return (
        {"x-zdr-requested": "true"} if os.getenv("ZDR_ENABLED", "true").lower() == "true" else {}
    )
