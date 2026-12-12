import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

SECRET_NAMES = {"authorization", "api_key", "token", "password", "secret", "x-admin-token", "x-confirmation"}


def safe(value):
    if isinstance(value, dict):
        return {key: "[REDACTED]" if key.lower() in SECRET_NAMES or key.lower().endswith("_token") else safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [safe(item) for item in value]
    if isinstance(value, str):
        for key, secret in os.environ.items():
            if secret and len(secret) >= 12 and (key.endswith("_TOKEN") or key.endswith("_SECRET") or key.endswith("_PASSWORD") or key.endswith("_API_KEY")):
                value = value.replace(secret, "[REDACTED]")
    return value


def setup_tracing():
    provider = TracerProvider(resource=Resource.create({"service.name": "nimbusdesk-agent"}))
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=5)))
    trace.set_tracer_provider(provider)
    return provider


class Trace:
    def __init__(self, request_id, configuration):
        self.request_id = str(request_id)
        self.configuration = configuration
        self.started = time.perf_counter()
        self.events = []
        self.tracer = trace.get_tracer("nimbusdesk")
        self.trace_id = None
        self.root_context = None

    @contextmanager
    def step(self, component, inputs=None):
        started = time.perf_counter()
        event = {"component": component, "input": safe(inputs), "output": None, "status": "running"}
        self.events.append(event)
        with self.tracer.start_as_current_span(component, context=self.root_context) as span:
            span.set_attribute("request.id", self.request_id)
            span.set_attribute("agent.config", self.configuration["version"])
            span.set_attribute("agent.config_hash", self.configuration["config_hash"])
            if self.root_context is None:
                self.root_context = trace.set_span_in_context(span)
                self.trace_id = format(span.get_span_context().trace_id, "032x")
            try:
                yield event
                event["status"] = "ok"
            except BaseException as exc:
                event["status"] = "cancelled" if isinstance(exc, BaseException) and type(exc).__name__ == "CancelledError" else "error"
                event["error"] = type(exc).__name__
                raise
            finally:
                event["duration_ms"] = round((time.perf_counter() - started) * 1000, 3)
                event["output"] = safe(event["output"])
                span.set_attribute("step.snapshot", json.dumps(event, ensure_ascii=False, default=str)[:24000])

    def export(self):
        result = {
            "request_id": self.request_id, "trace_id": self.trace_id,
            "config": self.configuration, "events": self.events,
            "duration_ms": round((time.perf_counter() - self.started) * 1000, 3),
        }
        directory = Path(os.getenv("ARTIFACT_DIR", "artifacts")) / "traces"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{self.request_id}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return result
