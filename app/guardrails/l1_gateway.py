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


def gateway_check(user_id: str) -> dict:
    rpm_ok = _global_rate_limiter.check_rate_limit(user_id)
    budget_ok = _global_rate_limiter.check_budget(user_id)
    return {"allowed": rpm_ok and budget_ok, "rpm_ok": rpm_ok, "budget_ok": budget_ok}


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
