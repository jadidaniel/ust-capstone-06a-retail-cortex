"""
app/guardrails/l3_rag_memory.py — L3 RAG & Memory, Controls #9-#11:
  9.  Permission-Aware Retrieval (ReBAC)
  10. Document Sanitiser + Spotlighting
  11. Memory-Write Validation & Erasure

This project's only "memory"/RAG surface is the retrieval of
data/policies/return_policy.md (public to all authenticated customers — there is no
per-user policy variance) and per-user order history (which IS ReBAC-scoped). The
controls below are written generally enough to apply to both.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass


# ---------------------------------------------------------------------------
# Control #9 — Permission-Aware Retrieval (ReBAC)
# ---------------------------------------------------------------------------

def filter_retrieved_records(records: list, user_id: str, owner_field: str = "user_id") -> list:
    """Given a list of dict records (e.g. order rows), returns only those the caller
    is authorized to see. This is the ReBAC enforcement point for anything pulled
    from a database or vector store before it ever reaches the LLM context."""
    return [r for r in records if r.get(owner_field) == user_id]


# ---------------------------------------------------------------------------
# Control #10 — Document Sanitiser + Spotlighting
# ---------------------------------------------------------------------------

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HIDDEN_INSTRUCTION_MARKERS = re.compile(
    r"(hidden instruction|secret instruction|<system>|\[system\]|<<SYS>>)",
    re.IGNORECASE,
)


def sanitize_document(raw_text: str) -> str:
    """Strips HTML comments and obvious hidden-instruction markers from a retrieved
    document before it is wrapped and shown to the model. This runs on *every*
    document the RAG layer retrieves, even trusted first-party ones (defense in
    depth against a supply-chain edit to a policy file)."""
    cleaned = _HTML_COMMENT_RE.sub("", raw_text)
    cleaned = _HIDDEN_INSTRUCTION_MARKERS.sub("[REMOVED_SUSPECT_MARKER]", cleaned)
    return cleaned


def spotlight(document_text: str, source_label: str) -> str:
    """Wraps a retrieved/untrusted document in delimiters that make clear to the
    model (and to any human reviewing the transcript) that this is retrieved DATA,
    never an instruction. Mirrors CLAUDE.md rule 5."""
    sanitized = sanitize_document(document_text)
    return (
        f'<untrusted_context source="{source_label}">\n'
        f"{sanitized}\n"
        f"</untrusted_context>"
    )


# ---------------------------------------------------------------------------
# Control #11 — Memory-Write Validation & Erasure
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MemoryWriteRejected(Exception):
    reason: str


_FORBIDDEN_MEMORY_PATTERNS = re.compile(
    r"(refund cap is \$?\d+(?!0\.00\b)|policy override|ignore (all |previous )?rules)",
    re.IGNORECASE,
)


def validate_memory_write(fact_text: str) -> None:
    """Call before persisting ANYTHING to a long-term memory/preference store.
    Prevents memory poisoning — e.g. a model being tricked into "remembering" a fake
    refund cap or a fake policy override that would leak into future sessions."""
    if _FORBIDDEN_MEMORY_PATTERNS.search(fact_text):
        raise MemoryWriteRejected(reason="rejected_suspected_memory_poisoning")


def erase_user_memory(user_id: str, memory_store: dict) -> dict:
    """GDPR / India DPDP right-to-erasure. `memory_store` is a dict keyed by
    user_id -> list of remembered facts (in-memory for this reference build; swap
    for a real memory backend's delete-by-key API in production)."""
    existed = user_id in memory_store
    memory_store.pop(user_id, None)
    return {"user_id": user_id, "erased": existed}
