"""
app/guardrails/audit.py — L6 Control #24 (OTel Audit Trail, SIEM & CI/Go-Live Gates).

Reference-build note: a real OTel Collector + SIEM backend is infrastructure this
sandbox cannot stand up. We emit real OpenTelemetry spans when the `opentelemetry-sdk`
package is installed (pointing at OTEL_EXPORTER_OTLP_ENDPOINT, per .env.example), and
gracefully degrade to structured JSON-lines written to `logs/audit.log` otherwise —
which is itself a legitimate, commonly-used "poor man's SIEM" ingestion format
(most SIEMs, including Splunk/Elastic, ingest JSON-lines directly). Either way every
event has the same shape, so a Sigma-style detection rule written against the log
file transfers directly to the OTel/SIEM path.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

try:
    from opentelemetry import trace  # type: ignore
    from opentelemetry.sdk.trace import TracerProvider  # type: ignore
    from opentelemetry.sdk.trace.export import BatchSpanProcessor  # type: ignore
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter  # type: ignore
    _HAS_OTEL = True
except ImportError:
    _HAS_OTEL = False

_LOG_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "logs")
_LOG_PATH = os.path.join(_LOG_DIR, "audit.log")

_tracer = None
if _HAS_OTEL:
    try:
        provider = TracerProvider()
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        if endpoint:
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
        trace.set_tracer_provider(provider)
        _tracer = trace.get_tracer(os.getenv("OTEL_SERVICE_NAME", "retail-cx-orchestrator"))
    except Exception:
        _tracer = None


def emit_audit_event(trace_id: str, user_id: str, event_type: str, attributes: dict) -> None:
    """Emits one audit event. Always writes the JSON-lines fallback (cheap, always
    available, and useful for the test suite to assert against) in addition to the
    real OTel span when the SDK + collector are available."""
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "trace_id": trace_id,
        "user_id": user_id,
        "event_type": event_type,
        "attributes": attributes,
    }

    os.makedirs(_LOG_DIR, exist_ok=True)
    with open(_LOG_PATH, "a") as f:
        f.write(json.dumps(record, default=str) + "\n")

    if _tracer is not None:
        with _tracer.start_as_current_span(event_type) as span:
            span.set_attribute("trace_id", trace_id)
            span.set_attribute("user_id", user_id)
            for k, v in attributes.items():
                try:
                    span.set_attribute(f"attr.{k}", str(v))
                except Exception:
                    pass


def read_recent_events(limit: int = 50) -> list:
    """Used by the Streamlit admin view and by tests. Reads the JSON-lines fallback
    log, which is always populated regardless of whether OTel is installed."""
    if not os.path.exists(_LOG_PATH):
        return []
    with open(_LOG_PATH) as f:
        lines = f.readlines()[-limit:]
    return [json.loads(line) for line in lines]
