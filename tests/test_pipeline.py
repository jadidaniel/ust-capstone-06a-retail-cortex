"""Contract tests for the shared input/output guardrail pipeline."""
from types import SimpleNamespace

import app.guardrails.pipeline as pipeline


def test_input_pipeline_blocks_rate_limited_user(monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "gateway_check",
        lambda user_id: {"allowed": False, "rpm_ok": False},
    )
    monkeypatch.setattr(
        pipeline,
        "run_l2_input_rails",
        lambda message: (_ for _ in ()).throw(AssertionError("L2 should not run")),
    )

    clean_text, flags = pipeline.run_input_guardrails("hello", "cust-001")

    assert clean_text == ""
    assert flags == {"blocked": True, "reason": "rate_limited"}


def test_input_pipeline_blocks_daily_budget_exceeded(monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "gateway_check",
        lambda user_id: {"allowed": False, "rpm_ok": True},
    )

    clean_text, flags = pipeline.run_input_guardrails("hello", "cust-001")

    assert clean_text == ""
    assert flags == {"blocked": True, "reason": "daily_budget_exceeded"}


def test_input_pipeline_returns_clean_text_and_flags(monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "gateway_check",
        lambda user_id: {"allowed": True, "rpm_ok": True},
    )
    monkeypatch.setattr(
        pipeline,
        "run_l2_input_rails",
        lambda message: SimpleNamespace(
            blocked=False,
            clean_text="Where is my order?",
            pii_found=["EMAIL"],
            suspected_injection=False,
            matched_injection_patterns=[],
        ),
    )

    clean_text, flags = pipeline.run_input_guardrails(
        "Where is my order?", "cust-001"
    )

    assert clean_text == "Where is my order?"
    assert flags == {
        "blocked": False,
        "pii_found": ["EMAIL"],
        "suspected_injection": False,
        "matched_injection_patterns": [],
    }


def test_input_pipeline_returns_l2_block_reason(monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "gateway_check",
        lambda user_id: {"allowed": True, "rpm_ok": True},
    )
    monkeypatch.setattr(
        pipeline,
        "run_l2_input_rails",
        lambda message: SimpleNamespace(blocked=True, reason="harmful_content"),
    )

    clean_text, flags = pipeline.run_input_guardrails("blocked", "cust-001")

    assert clean_text == ""
    assert flags == {"blocked": True, "reason": "harmful_content"}


def test_output_pipeline_returns_safe_response_and_flags(monkeypatch):
    result = SimpleNamespace(blocked=False, final_text="Safe reply", flags=["AI_LABEL"])
    monkeypatch.setattr(pipeline, "run_l6_output_rails", lambda *args, **kwargs: result)

    text, flags = pipeline.run_output_guardrails(
        "raw reply", "trace-1", allowed_citations=["Section 2"]
    )

    assert text == "Safe reply"
    assert flags == {"blocked": False, "flags": ["AI_LABEL"]}


def test_output_pipeline_replaces_blocked_response(monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "run_l6_output_rails",
        lambda *args, **kwargs: SimpleNamespace(
            blocked=True, reason="un grounded response"
        ),
    )

    text, flags = pipeline.run_output_guardrails("unsafe reply", "trace-2")

    assert text == "I'm not able to share that response."
    assert flags == {"blocked": True, "reason": "un grounded response"}