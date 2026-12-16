"""
app/rag/policy_retriever.py — retrieves relevant sections of
data/policies/return_policy.md (L3 RAG layer).

Uses ChromaDB when installed (real embedding-based semantic retrieval, persisted to
.chroma/). Falls back to a dependency-free TF-IDF-ish keyword retriever (pure
stdlib) when chromadb isn't installed — which is exactly the situation in this
sandbox. Both paths return the same shape, so app/agents/cx_resolution.py doesn't
need to know or care which one is active.
"""
from __future__ import annotations

import os
import re
from collections import Counter

try:
    import chromadb  # type: ignore
    _HAS_CHROMADB = True
except ImportError:
    _HAS_CHROMADB = False

POLICY_PATH = os.getenv(
    "POLICY_DOCS_PATH",
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "policies"),
)


def _load_sections() -> list:
    """Splits return_policy.md into (heading, text) sections on '## '."""
    path = os.path.join(POLICY_PATH, "return_policy.md")
    with open(path) as f:
        content = f.read()
    raw_sections = re.split(r"\n(?=## )", content)
    sections = []
    for s in raw_sections:
        s = s.strip()
        if not s:
            continue
        heading_match = re.match(r"##\s*(.+)", s)
        heading = heading_match.group(1) if heading_match else "Preamble"
        sections.append({"heading": heading, "text": s})
    return sections


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list:
    return _TOKEN_RE.findall(text.lower())


class _KeywordRetriever:
    """Dependency-free fallback: scores each section by overlapping-token count
    against the query, like a crude TF without IDF. Good enough for a small, fixed
    policy document; swapped automatically for ChromaDB's real embeddings when that
    package is installed."""

    def __init__(self):
        self.sections = _load_sections()
        self._section_tokens = [Counter(_tokenize(s["text"])) for s in self.sections]

    def query(self, query_text: str, top_k: int = 2) -> list:
        q_tokens = set(_tokenize(query_text))
        scores = []
        for i, tokens in enumerate(self._section_tokens):
            score = sum(tokens[t] for t in q_tokens)
            scores.append((score, i))
        scores.sort(reverse=True)
        return [self.sections[i] for score, i in scores[:top_k] if score > 0] or self.sections[:1]


class _ChromaRetriever:
    def __init__(self):
        self.sections = _load_sections()
        self._client = chromadb.PersistentClient(path=os.path.join(os.path.dirname(__file__), "..", "..", ".chroma"))
        self._collection = self._client.get_or_create_collection("return_policy")
        if self._collection.count() == 0:
            self._collection.add(
                documents=[s["text"] for s in self.sections],
                ids=[f"section-{i}" for i in range(len(self.sections))],
                metadatas=[{"heading": s["heading"]} for s in self.sections],
            )

    def query(self, query_text: str, top_k: int = 2) -> list:
        result = self._collection.query(query_texts=[query_text], n_results=top_k)
        docs = result["documents"][0]
        metas = result["metadatas"][0]
        return [{"heading": m["heading"], "text": d} for d, m in zip(docs, metas)]


_retriever = None


def get_retriever():
    global _retriever
    if _retriever is None:
        _retriever = _ChromaRetriever() if _HAS_CHROMADB else _KeywordRetriever()
    return _retriever


def retrieve_policy_sections(query_text: str, top_k: int = 2) -> list:
    return get_retriever().query(query_text, top_k=top_k)
