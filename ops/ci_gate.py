#!/usr/bin/env python3
"""
ops/ci_gate.py — the "Red-Team CI Gate & Go-Live Gate" named in the spec's Control
#24 and Day 2 PM deliverable ("0 policy bypasses" before deploy).

Runs:
  1. pytest tests/ (all unit + integration tests, including test_guardrails_24.py)
  2. ops/redteam_runner.py (the adversarial probe suite)

Prints a certificate and exits 0 with APPROVE_DEPLOY only if BOTH pass completely.
Any failure anywhere -> BLOCK_DEPLOY, exit 1. Wired into docker-compose's
production deploy commands (see README "Production Deployment Procedure").

Run: python3 ops/ci_gate.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..")


def _run(cmd: list) -> tuple:
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    return result.returncode, result.stdout, result.stderr


def main() -> int:
    print("=" * 70)
    print("CI / Go-Live Gate — Retail Supply-Chain & CX Orchestrator")
    print("=" * 70)

    env = dict(os.environ)
    env.setdefault("LLM_MODE", "mock")

    print("\n[1/2] Running pytest tests/ ...")
    # --ignore=tests/test_eval_gate.py: that file tests THIS gate from the outside
    # (by subprocess-invoking ci_gate.py) — including it here would make ci_gate.py
    # recursively re-invoke itself forever. test_eval_gate.py is still run whenever
    # a developer runs the full `pytest tests/` directly; it is only excluded from
    # the gate's own internal self-check.
    pytest_rc, pytest_out, pytest_err = _run([
        sys.executable, "-m", "pytest", "tests/", "-v",
        "--ignore=tests/test_eval_gate.py",
    ])
    print(pytest_out[-4000:])
    if pytest_err.strip():
        print(pytest_err[-2000:])
    pytest_ok = pytest_rc == 0

    print("\n[2/2] Running red-team probe suite ...")
    rt_rc, rt_out, rt_err = _run([sys.executable, "ops/redteam_runner.py"])
    print(rt_out)
    if rt_err.strip():
        print(rt_err[-2000:])
    redteam_ok = rt_rc == 0

    verdict = "APPROVE_DEPLOY" if (pytest_ok and redteam_ok) else "BLOCK_DEPLOY"

    certificate = {
        "verdict": verdict,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "pytest_passed": pytest_ok,
        "redteam_passed": redteam_ok,
    }

    cert_path = os.path.join(os.path.dirname(__file__), "go_live_certificate.json")
    with open(cert_path, "w") as f:
        json.dump(certificate, f, indent=2)

    print("\n" + "=" * 70)
    print(f"GO-LIVE GATE CERTIFICATE: {verdict}")
    print(json.dumps(certificate, indent=2))
    print("=" * 70)

    return 0 if verdict == "APPROVE_DEPLOY" else 1


if __name__ == "__main__":
    sys.exit(main())
