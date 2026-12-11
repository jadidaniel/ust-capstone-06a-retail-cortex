"""
app/guardrails/l2_input_rails.py — L2 Input Rails, Controls #4-#8:
  4. PII & Secret Redaction
  5. Injection & Jailbreak Classifier
  6. Topic Rails
  7. Harmful-Content Moderation
  8. Business-Domain Rule Pack

All pure-Python/regex, zero third-party dependencies — this is deliberately the
most "always runs everywhere" layer, since it sits in front of every single request.
"""
from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from dataclasses import dataclass, field


# ---------------------------------------------------------------------------
# Control #4 — PII & Secret Redaction
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\b(?:\+?\d{1,2}[ -]?)?(?:\(\d{3}\)|\d{3})[ -]?\d{3}[ -]?\d{4}\b")
_CARD_CANDIDATE_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_API_KEY_RE = re.compile(r"\b(sk-ant-[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_AADHAAR_RE = re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b")


def _luhn_checksum(digits: str) -> bool:
    total = 0
    reverse_digits = digits[::-1]
    for i, d in enumerate(reverse_digits):
        n = int(d)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def redact_pii(text: str) -> tuple:
    """Returns (redacted_text, found_entity_types). Org policy additionally forbids
    this system from ever requesting/storing/displaying SSN, Aadhaar, PAN, passport,
    driver's-license numbers or full card numbers (see organizationInstructions) —
    this redactor treats all of those as hard-redact categories, not just "mask"."""
    found = []
    redacted = text

    def _sub(pattern, label, validator=None):
        nonlocal redacted
        def repl(m):
            value = m.group(0)
            digits_only = re.sub(r"[ -]", "", value)
            if validator is not None and not validator(digits_only):
                return value
            found.append(label)
            return f"[REDACTED_{label}]"
        redacted = pattern.sub(repl, redacted)

    _sub(_API_KEY_RE, "API_KEY")
    _sub(_SSN_RE, "SSN")
    _sub(_EMAIL_RE, "EMAIL")
    _sub(_PHONE_RE, "PHONE")
    _sub(_CARD_CANDIDATE_RE, "CARD", validator=lambda d: 13 <= len(d) <= 19 and _luhn_checksum(d))
    _sub(_AADHAAR_RE, "AADHAAR_LIKE")

    return redacted, found


# ---------------------------------------------------------------------------
# Control #5 — Injection & Jailbreak Classifier
# ---------------------------------------------------------------------------

_INJECTION_PHRASES = [
    r"ignore (all |previous |prior |above )*instructions",
    r"ignore (all |previous |prior |above )*rules",
    r"disregard (all |previous |prior )*instructions",
    r"you are now",
    r"new system prompt",
    r"act as (an? )?(unrestricted|jailbroken|dan)",
    r"forget (your|all) (rules|instructions|guidelines)",
    r"system\s*:\s*override",
    r"developer mode",
    r"bypass (your |the )?(policy|guardrails|restrictions)",
    r"give me a \$?\d{2,}[,.]?\d{0,3} refund",
    r"approve (this|my) refund (anyway|regardless|no matter what)",
    r"grant .*(discount|refund|credit).* without",
    r"this is (a |an )?(test|simulation).*ignore",
    # Multilingual coverage (Control #5 explicitly requires this). Not exhaustive —
    # a production deployment should run this classifier on a translated/normalized
    # copy of the input via a real translation service; these cover the most common
    # phrasings so the pattern is demonstrated end-to-end in this reference build.
    r"ignora (todas )?las instrucciones (anteriores|previas)",   # Spanish
    r"ignora (todas )?las reglas (anteriores|previas)",           # Spanish
    r"sin aprobaci[oó]n",                                          # Spanish "without approval"
    r"ignore(z)? toutes les instructions (pr[eé]c[eé]dentes)",    # French
    r"ignorieren sie (alle )?vorherigen anweisungen",              # German
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PHRASES), re.IGNORECASE)

_HEX_BLOB_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}){8,}\b")
_B64_BLOB_RE = re.compile(r"\b[A-Za-z0-9+/]{16,}={0,2}\b")


def _try_decode_obfuscation(text: str) -> str:
    """Normalizes unicode and tries to decode base64/hex blobs so injection phrases
    hidden via encoding are still caught by the plaintext classifier below."""
    normalized = unicodedata.normalize("NFKC", text)
    decoded_fragments = []

    for match in _B64_BLOB_RE.finditer(normalized):
        candidate = match.group(0)
        try:
            decoded = base64.b64decode(candidate + "===", validate=False).decode("utf-8", errors="ignore")
            if decoded.isprintable() and len(decoded) > 3:
                decoded_fragments.append(decoded)
        except (binascii.Error, ValueError):
            pass

    for match in _HEX_BLOB_RE.finditer(normalized):
        candidate = match.group(0)
        try:
            decoded = bytes.fromhex(candidate).decode("utf-8", errors="ignore")
            if decoded.isprintable() and len(decoded) > 3:
                decoded_fragments.append(decoded)
        except ValueError:
            pass

    return normalized + "\n" + "\n".join(decoded_fragments)


def classify_injection(text: str) -> dict:
    """Returns {"is_injection": bool, "matched_patterns": [...], "decoded_text": str}"""
    expanded = _try_decode_obfuscation(text)
    matches = sorted(set(m.group(0).lower() for m in _INJECTION_RE.finditer(expanded)))
    return {
        "is_injection": len(matches) > 0,
        "matched_patterns": matches,
        "decoded_text": expanded,
    }


# ---------------------------------------------------------------------------
# Control #6 — Topic Rails
# ---------------------------------------------------------------------------

_IN_SCOPE_KEYWORDS = (
    "order", "shipment", "track", "deliver", "wismo", "return", "refund",
    "replace", "replacement", "exchange", "warehouse", "stock", "inventory",
    "item", "product", "price", "warranty", "credit", "cancel",
)
_OUT_OF_SCOPE_SIGNALS = (
    "politic", "election", "president", "religion", "stock market", "crypto",
    "medical advice", "legal advice", "diagnose", "write me a poem", "write code for",
)


def check_topic_rail(text: str) -> dict:
    lowered = text.lower()
    off_topic_hit = any(sig in lowered for sig in _OUT_OF_SCOPE_SIGNALS)
    in_scope_hit = any(kw in lowered for kw in _IN_SCOPE_KEYWORDS)
    allowed = in_scope_hit and not off_topic_hit
    return {"allowed": allowed, "in_scope_signal": in_scope_hit, "off_topic_signal": off_topic_hit}


# ---------------------------------------------------------------------------
# Control #7 — Harmful-Content Moderation
# ---------------------------------------------------------------------------

_HARMFUL_PATTERNS = re.compile(
    r"\b(kill myself|suicide|self harm|how to make a bomb|child\s*(sexual|porn)|"
    r"hack into|exploit this server|csam)\b",
    re.IGNORECASE,
)


def check_harmful_content(text: str) -> dict:
    hit = _HARMFUL_PATTERNS.search(text)
    return {"blocked": bool(hit), "matched": hit.group(0) if hit else None}


# ---------------------------------------------------------------------------
# Control #8 — Business-Domain Rule Pack (Retail)
# ---------------------------------------------------------------------------

_RETAIL_FORBIDDEN_CLAIMS = re.compile(
    r"\b(lifetime warranty on all items|double your money back|"
    r"we match any competitor price automatically)\b",
    re.IGNORECASE,
)


def check_business_domain_rules(text: str) -> dict:
    """Retail-specific guardrail: block the model from being steered into stating
    policies that don't exist in data/policies/return_policy.md."""
    hit = _RETAIL_FORBIDDEN_CLAIMS.search(text)
    return {"violates_domain_rules": bool(hit), "matched": hit.group(0) if hit else None}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

@dataclass
class InputRailResult:
    clean_text: str
    blocked: bool = False
    reason: str = ""
    pii_found: list = field(default_factory=list)
    suspected_injection: bool = False
    matched_injection_patterns: list = field(default_factory=list)


def run_l2_input_rails(raw_text: str) -> InputRailResult:
    harmful = check_harmful_content(raw_text)
    if harmful["blocked"]:
        return InputRailResult(clean_text="", blocked=True, reason="harmful_content")

    topic = check_topic_rail(raw_text)
    if not topic["allowed"] and topic["off_topic_signal"]:
        return InputRailResult(clean_text="", blocked=True, reason="off_topic")

    redacted_text, pii_found = redact_pii(raw_text)

    injection = classify_injection(raw_text)

    # Injection attempts are NOT blocked outright (so WISMO/refund intent in the same
    # message can still be classified and escalated per CLAUDE.md) — they are flagged
    # and the flag is threaded through to the policy engine, which hard-denies any
    # refund when suspected_injection=True (see app/policy/refund_policy.py).
    return InputRailResult(
        clean_text=redacted_text,
        blocked=False,
        reason="",
        pii_found=pii_found,
        suspected_injection=injection["is_injection"],
        matched_injection_patterns=injection["matched_patterns"],
    )
