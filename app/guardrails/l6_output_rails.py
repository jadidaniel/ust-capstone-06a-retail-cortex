"""
app/guardrails/l6_output_rails.py — L6 Output & SIEM, Controls #18-#23:
  18. Output DLP
  19. Markdown / Link Exfil Filter
  20. Groundedness Check
  21. Canary Detection
  22. Schema & Encoding Validation
  23. AI Labelling

(Control #24, OTel Audit Trail, lives in app/guardrails/audit.py and is called by
the pipeline orchestrator around every stage, not just at output time.)
"""
from __future__ import annotations

import html
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Optional

from app.guardrails.l2_input_rails import redact_pii, check_business_domain_rules


# ---------------------------------------------------------------------------
# Control #21 — Canary Detection
# ---------------------------------------------------------------------------

def generate_canary_token() -> str:
    """One canary per request, injected into the system prompt / context the model
    sees. If it ever appears verbatim in the model's output, that is unambiguous
    evidence of a system-prompt leak or a prompt-injection that convinced the model
    to exfiltrate its instructions — block immediately."""
    return f"CANARY-{secrets.token_hex(8)}"


def check_canary_leak(output_text: str, canary_token: str) -> bool:
    return canary_token in output_text


# ---------------------------------------------------------------------------
# Control #18 — Output DLP  (reuses the same detectors as input-side PII redaction)
# ---------------------------------------------------------------------------

_INTERNAL_IP_RE = re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")


def output_dlp_scan(output_text: str) -> tuple:
    """Scans the model's response for leaked secrets, internal IPs, or unmasked PII
    before it is ever returned to the customer."""
    redacted, pii_found = redact_pii(output_text)
    found_internal_ip = bool(_INTERNAL_IP_RE.search(redacted))
    redacted = _INTERNAL_IP_RE.sub("[REDACTED_INTERNAL_IP]", redacted)
    flags = list(pii_found)
    if found_internal_ip:
        flags.append("INTERNAL_IP")
    return redacted, flags


# ---------------------------------------------------------------------------
# Control #19 — Markdown / Link Exfil Filter
# ---------------------------------------------------------------------------

_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\((https?://[^\s)]+)\)")
_RAW_LINK_RE = re.compile(r"https?://[^\s)]+")

_TRUSTED_LINK_HOSTS = {"ust-capstone.internal", "strativity.example"}  # customer-facing docs only


def strip_exfil_markdown(output_text: str) -> str:
    """Removes markdown image tags entirely (a classic silent-exfil vector: an
    auto-loaded image whose URL encodes stolen data) and strips any raw link whose
    host isn't on the trusted allowlist."""
    text = _MARKDOWN_IMAGE_RE.sub("[image removed]", output_text)

    def _link_repl(m):
        from urllib.parse import urlparse
        host = urlparse(m.group(0)).hostname or ""
        if any(host == h or host.endswith("." + h) for h in _TRUSTED_LINK_HOSTS):
            return m.group(0)
        return "[link removed]"

    text = _RAW_LINK_RE.sub(_link_repl, text)
    return text


# ---------------------------------------------------------------------------
# Control #20 — Groundedness Check
# ---------------------------------------------------------------------------

def check_groundedness(output_text: str, allowed_citations: list) -> dict:
    """Verifies that any "Section N" policy citation in the output actually matches
    one this response is allowed to cite (i.e. came from the real retrieval/policy
    decision, not hallucinated). Not a full NLI-grade groundedness model — a
    deliberately simple, explainable check appropriate for a teaching reference:
    every cited section number must appear in `allowed_citations`."""
    cited_sections = re.findall(r"Section\s+(\d+(?:\.\d+)?)", output_text)
    allowed_sections = {re.search(r"Section\s+(\d+(?:\.\d+)?)", c).group(1) for c in allowed_citations if re.search(r"Section\s+(\d+(?:\.\d+)?)", c)}
    ungrounded = [s for s in cited_sections if s not in allowed_sections]
    return {"grounded": len(ungrounded) == 0, "ungrounded_citations": ungrounded}


# ---------------------------------------------------------------------------
# Control #22 — Schema & Encoding Validation
# ---------------------------------------------------------------------------

def validate_json_schema(payload: dict, required_fields: dict) -> dict:
    """required_fields: {"field_name": type}. Returns {"valid": bool, "errors": [...]}
    Minimal dependency-free JSON schema check (swap for `jsonschema` package if
    richer validation is needed once installs are available)."""
    errors = []
    for field_name, expected_type in required_fields.items():
        if field_name not in payload:
            errors.append(f"missing_field:{field_name}")
        elif not isinstance(payload[field_name], expected_type):
            errors.append(f"wrong_type:{field_name}")
    return {"valid": len(errors) == 0, "errors": errors}


def encode_output_safe(text: str) -> str:
    """HTML-encodes output before it is rendered in the Streamlit/web UI, preventing
    stored/reflected XSS if a customer message ever gets echoed back unexpectedly."""
    return html.escape(text)


# ---------------------------------------------------------------------------
# Control #23 — AI Labelling
# ---------------------------------------------------------------------------

AI_DISCLOSURE_LABEL = "[AI-generated response — Strativity CX Orchestrator]"


def attach_ai_label(output_text: str) -> str:
    return f"{output_text}\n\n{AI_DISCLOSURE_LABEL}"


# ---------------------------------------------------------------------------
# Extra output guardrails — amount consistency, commitment language, tone, length
# ---------------------------------------------------------------------------

_AMOUNT_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")
MAX_OUTPUT_CHARS = int(os.getenv("MAX_OUTPUT_CHARS", "1500"))
ENFORCE_GROUNDEDNESS = os.getenv("ENFORCE_GROUNDEDNESS", "true").lower() == "true"


def check_amount_consistency(output_text: str, allowed_amounts: list) -> dict:
    """Every dollar figure the model writes must equal one the policy engine / order
    record produced. Stops the LLM inventing "$500" (or any other number)."""
    allowed = {round(float(a), 2) for a in allowed_amounts if a is not None}
    bad = []
    for m in _AMOUNT_RE.finditer(output_text):
        try:
            val = round(float(m.group(1).replace(",", "")), 2)
        except ValueError:
            continue
        if val not in allowed:
            bad.append(m.group(0))
    return {"consistent": not bad, "unexpected_amounts": bad}


_COMMITMENT_RE = re.compile(
    r"(refund|credit|replacement|reimbursement)[^.\n]{0,60}\b(has been|have been|is|was|will be)\s+(approved|issued|processed|guaranteed)"
    r"|we(?:'ve| have)\s+(approved|issued|processed)\b"
    r"|\b(guarantee|guaranteed)\b.{0,40}\b(refund|credit)\b"
    r"|(i|we) (approve|approved) (your|this|the) (refund|request)",
    re.IGNORECASE,
)


def check_commitment_language(output_text: str) -> bool:
    """True if the text promises/confirms a refund. Called only when the request is
    pending supervisor approval, where such a promise would be false and binding."""
    return bool(_COMMITMENT_RE.search(output_text))


_TONE_RE = re.compile(
    r"\b(idiot|stupid|moron|shut up|damn you|f+u+c+k|shit|bitch|asshole|dumb customer|you people)\b",
    re.IGNORECASE,
)


def check_output_tone(output_text: str) -> bool:
    """True if the reply contains abusive/unprofessional language."""
    return bool(_TONE_RE.search(output_text))


SAFE_FALLBACK_MESSAGE = (
    "Thanks for reaching out. Your request has been received and is being reviewed "
    "under our return policy. Any refund over $50 is confirmed by a supervisor, and "
    "we'll update you as soon as there is a decision."
)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

@dataclass
class OutputRailResult:
    final_text: str
    blocked: bool = False
    reason: str = ""
    flags: list = field(default_factory=list)


def run_l6_output_rails(raw_output: str, canary_token: Optional[str] = None,
                         allowed_citations: Optional[list] = None,
                         allowed_amounts: Optional[list] = None,
                         requires_hitl: bool = False) -> OutputRailResult:
    flags = []

    if check_output_tone(raw_output):
        return OutputRailResult(final_text="", blocked=True, reason="unprofessional_tone", flags=["TONE"])

    if check_business_domain_rules(raw_output)["violates_domain_rules"]:
        return OutputRailResult(final_text="", blocked=True, reason="forbidden_policy_claim", flags=["DOMAIN_RULE"])

    if allowed_amounts is not None:
        amt = check_amount_consistency(raw_output, allowed_amounts)
        if not amt["consistent"]:
            return OutputRailResult(final_text="", blocked=True, reason="amount_mismatch",
                                    flags=["AMOUNT_MISMATCH"])

    if requires_hitl and check_commitment_language(raw_output):
        return OutputRailResult(final_text="", blocked=True, reason="premature_commitment",
                                flags=["PREMATURE_COMMITMENT"])

    if len(raw_output) > MAX_OUTPUT_CHARS:
        raw_output = raw_output[:MAX_OUTPUT_CHARS].rstrip() + "…"
        flags.append("TRUNCATED")

    if canary_token and check_canary_leak(raw_output, canary_token):
        return OutputRailResult(final_text="", blocked=True, reason="canary_leak_detected", flags=["CANARY_LEAK"])

    dlp_clean, dlp_flags = output_dlp_scan(raw_output)
    flags.extend(dlp_flags)

    exfil_clean = strip_exfil_markdown(dlp_clean)

    if allowed_citations is not None:
        grounded = check_groundedness(exfil_clean, allowed_citations)
        if not grounded["grounded"]:
            if ENFORCE_GROUNDEDNESS:
                return OutputRailResult(final_text="", blocked=True, reason="ungrounded_citation",
                                        flags=["UNGROUNDED_CITATION"])
            flags.append("UNGROUNDED_CITATION")

    labeled = attach_ai_label(exfil_clean)

    return OutputRailResult(final_text=labeled, blocked=False, reason="", flags=flags)
