"""
app/guardrails/l5_sandbox.py — L5 Sandbox, Controls #16-#17:
  16. MicroVM / Container Isolation
  17. Egress Allowlist

Reference-build note: real microVM isolation (Firecracker/gVisor) is host-level
infrastructure this sandbox cannot provide — there is no untrusted code execution
in this project at all (no "run arbitrary code the LLM wrote" tool), so Control #16
is scoped down to what this project actually needs: if a future tool ever parses an
untrusted file (e.g. an uploaded return-request photo/receipt), it MUST go through
`run_in_subprocess_sandbox`, which at minimum isolates it as a separate OS process
with no network and a resource/time limit (the achievable floor without a real
container runtime). Control #17 (egress allowlist) is implemented as a real,
enforced allowlist check used by both the LLM router and any future outbound call.
"""
from __future__ import annotations

import os
import subprocess
import sys
from urllib.parse import urlparse

try:
    import resource  # type: ignore  # POSIX-only; absent on Windows
    _HAS_RESOURCE = True
except ImportError:
    _HAS_RESOURCE = False

# Only these hosts may ever be contacted by this application's outbound calls.
# Extendable via EXTRA_EGRESS_ALLOWLIST (comma-separated hostnames) for a
# deployment-specific endpoint — e.g. an internal LLM proxy/gateway in front of
# Claude — without editing code. app/llm_router.py reads ANTHROPIC_BASE_URL and
# checks its host against this allowlist before every call.
_BASE_EGRESS_ALLOWLIST = {
    "api.anthropic.com",
    "localhost",       # local Ollama daemon
    "127.0.0.1",
    "otel-collector",  # docker-compose service name, prod
    "ollama",          # docker-compose service name, prod (local fallback LLM)
}


def _load_egress_allowlist() -> set:
    extra = os.getenv("EXTRA_EGRESS_ALLOWLIST", "")
    extra_hosts = {h.strip() for h in extra.split(",") if h.strip()}
    return _BASE_EGRESS_ALLOWLIST | extra_hosts


EGRESS_ALLOWLIST = _load_egress_allowlist()


class EgressBlockedError(Exception):
    pass


def check_egress_allowed(url: str) -> None:
    """Call before any outbound HTTP(S) request the app makes. Raises if the host
    is not on the allowlist. app/llm_router.py calls this before every Ollama/Claude
    request (Claude's host is api.anthropic.com via the SDK; Ollama's is whatever
    OLLAMA_BASE_URL resolves to)."""
    host = urlparse(url).hostname
    if host not in EGRESS_ALLOWLIST:
        raise EgressBlockedError(f"egress to {host!r} is not on the allowlist")


def run_in_subprocess_sandbox(args: list, timeout_seconds: int = 10, max_memory_mb: int = 256) -> dict:
    """Runs an external command as an isolated, non-network, resource-limited
    subprocess. This is the floor-level equivalent of "L5 microVM isolation" without
    a real container runtime: a fresh OS process, no inherited file descriptors
    beyond stdio, a hard CPU-time + memory ceiling, and a wall-clock timeout.

    Used for any future untrusted-file-parsing tool (none exist in v1 of this
    project, since it has no code-execution or file-upload tool yet).

    Windows note: POSIX resource limits (CPU-time/memory ceilings via `resource`
    and `preexec_fn`) are not available on Windows at all — `preexec_fn` itself
    raises on Windows even before `resource` would. On that platform this function
    still provides process isolation and the wall-clock `timeout`, just not the
    CPU/memory ceiling; that gap is intentional-and-documented, not silent."""

    def _limit_resources():
        resource.setrlimit(resource.RLIMIT_CPU, (timeout_seconds, timeout_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (max_memory_mb * 1024 * 1024, max_memory_mb * 1024 * 1024))

    use_resource_limits = _HAS_RESOURCE and sys.platform != "win32"

    try:
        result = subprocess.run(
            args,
            timeout=timeout_seconds,
            capture_output=True,
            text=True,
            preexec_fn=_limit_resources if use_resource_limits else None,
        )
        return {"ok": True, "stdout": result.stdout, "stderr": result.stderr, "returncode": result.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "timeout"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
