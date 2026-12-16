"""
app/guardrails/auth.py — L1 Control #1 (OIDC Auth & Virtual Keys) + L4 Control #12
(OBO User-Scoped Tokens).

Reference-build note: a real OIDC IdP (Auth0/Okta/Keycloak) is enterprise
infrastructure this sandbox cannot stand up. We implement the *mechanism* OIDC gives
you — a signed, time-bound, audience-scoped identity token that tool calls carry
on-behalf-of the user — with a minimal local JWT-style token (HMAC-SHA256 signed,
stdlib `hmac`/`hashlib` only, no external JWT library needed). Swapping in a real
OIDC IdP later means replacing `issue_session_token`/`verify_session_token` with
calls to that IdP's token endpoint; every caller downstream is unaffected because
they only depend on the `Identity` dataclass this module returns.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Optional

_SECRET = os.getenv("JWT_SIGNING_SECRET", "dev-only-insecure-secret-change-me")
_ISSUER = os.getenv("OIDC_ISSUER", "https://auth.ust-capstone.internal")
_AUDIENCE = os.getenv("OIDC_AUDIENCE", "retail-cx-orchestrator")
_DEFAULT_TTL_SECONDS = 15 * 60


class IdentityError(Exception):
    pass


@dataclass(frozen=True)
class Identity:
    user_id: str
    role: str  # "customer" | "supervisor"
    issued_at: int
    expires_at: int


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    padding = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + padding)


def issue_session_token(user_id: str, role: str = "customer", ttl_seconds: int = _DEFAULT_TTL_SECONDS) -> str:
    """Mints a mock-OIDC-style bearer token. In production this is replaced by a
    real OIDC authorization-code or client-credentials flow against OIDC_ISSUER."""
    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "iss": _ISSUER,
        "aud": _AUDIENCE,
        "sub": user_id,
        "role": role,
        "iat": now,
        "exp": now + ttl_seconds,
    }
    header_b64 = _b64url(json.dumps(header, separators=(",", ":")).encode())
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{header_b64}.{payload_b64}".encode()
    signature = hmac.new(_SECRET.encode(), signing_input, hashlib.sha256).digest()
    sig_b64 = _b64url(signature)
    return f"{header_b64}.{payload_b64}.{sig_b64}"


def verify_session_token(authorization_header: str, require_role: Optional[str] = None) -> Identity:
    """Verifies the bearer token's signature, issuer, audience, and expiry, then
    enforces an optional role requirement (e.g. the supervisor HITL endpoints)."""
    if not authorization_header:
        raise IdentityError("missing_authorization_header")

    token = authorization_header
    if token.lower().startswith("bearer "):
        token = token[7:]

    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
    except ValueError:
        raise IdentityError("malformed_token")

    signing_input = f"{header_b64}.{payload_b64}".encode()
    expected_sig = hmac.new(_SECRET.encode(), signing_input, hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)
    if not hmac.compare_digest(expected_sig, actual_sig):
        raise IdentityError("invalid_signature")

    payload = json.loads(_b64url_decode(payload_b64))

    if payload.get("iss") != _ISSUER:
        raise IdentityError("invalid_issuer")
    if payload.get("aud") != _AUDIENCE:
        raise IdentityError("invalid_audience")
    if int(payload.get("exp", 0)) < int(time.time()):
        raise IdentityError("token_expired")

    identity = Identity(
        user_id=payload["sub"],
        role=payload.get("role", "customer"),
        issued_at=payload["iat"],
        expires_at=payload["exp"],
    )
    if require_role is not None and identity.role != require_role:
        raise IdentityError(f"requires_role_{require_role}")
    return identity
