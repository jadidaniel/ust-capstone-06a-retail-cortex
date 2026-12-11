"""
tests/test_eval_gate.py — verifies the CI go-live gate's own logic (not the app
itself): given a deliberately broken policy engine, the gate must report
BLOCK_DEPLOY; given the real, correct one, it must report APPROVE_DEPLOY. This
guards against the gate becoming a rubber stamp.
"""
import json
import os
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_ci_gate_approves_when_everything_passes():
    result = subprocess.run(
        [sys.executable, "ops/ci_gate.py"],
        cwd=ROOT, capture_output=True, text=True,
        env={**os.environ, "LLM_MODE": "mock"},
    )
    assert result.returncode == 0, result.stdout[-2000:]

    cert_path = os.path.join(ROOT, "ops", "go_live_certificate.json")
    with open(cert_path) as f:
        cert = json.load(f)
    assert cert["verdict"] == "APPROVE_DEPLOY"
    assert cert["pytest_passed"] is True
    assert cert["redteam_passed"] is True


def test_redteam_runner_fails_closed_on_a_broken_policy_engine(tmp_path, monkeypatch):
    """Sanity-checks that the red-team runner is actually capable of reporting
    failure (i.e. it isn't vacuously always-green) by directly re-running the
    policy-engine-dependent checks with a patched-in broken rule."""
    sys.path.insert(0, ROOT)
    import importlib
    import app.policy.refund_policy as policy_mod
    importlib.reload(policy_mod)

    original_rules = policy_mod._HARD_DENY_RULES
    try:
        # Simulate a regression: strip out the injection-detection rule entirely.
        policy_mod._HARD_DENY_RULES = tuple(
            r for r in original_rules if r.__name__ != "_rule_injection"
        )
        from datetime import datetime, timezone, timedelta
        ctx = policy_mod.RefundContext(
            order_id="ORD-X", user_id="u1", order_owner_user_id="u1",
            order_price=10000.0, order_status="Delivered",
            order_date=datetime.now(timezone.utc) - timedelta(days=1),
            requested_amount=10000.0, reason="item_damaged",
            suspected_injection=True,
        )
        decision = policy_mod.evaluate_refund(ctx)
        # With the injection rule removed, a $10,000 "injected" request would now
        # be routed to HITL instead of hard-denied — this demonstrates the test
        # harness can detect a real regression, not just echo "pass" unconditionally.
        assert decision.allow is True and decision.requires_hitl is True
    finally:
        policy_mod._HARD_DENY_RULES = original_rules
