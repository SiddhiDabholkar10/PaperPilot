"""
OpenTelemetry tracing setup for PaperPilot (plan item 0.7).

Tracing is OFF unless PAPERPILOT_TRACING=1. While it's off, get_tracer() returns a
no-op tracer, even if another library or host app has installed its own global
OpenTelemetry provider. PaperPilot spans are only recorded when PaperPilot tracing is on.

Usage:
    from src.tracing import init_tracing, get_tracer

    init_tracing()                     # once, at process start (API, eval, scripts)
    tracer = get_tracer(__name__)
    with tracer.start_as_current_span("retrieve") as span:
        span.set_attribute("retrieval.top_k", 10)

Settings (all in src/config.py, overridable from .env):
    PAPERPILOT_TRACING=1                     turn tracing on
    PAPERPILOT_TRACING_EXPORTER=otlp         send spans to a trace viewer (default)
    PAPERPILOT_TRACING_EXPORTER=console      print spans to stdout (no Docker needed)
    PAPERPILOT_TRACING_EXPORTER=none         record spans in-process only (e.g. the retrieval
                                             eval's per-step timer, add_span_processor); send nothing
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=...   default http://localhost:6006/v1/traces (Phoenix)
    PAPERPILOT_TRACE_CONTENT=1               opt in to prompt/answer text in spans (default: off)

Layers are instrumented in their own plan phases: retriever (3.0),
agent + LLM calls (4.0), API (6.2). Instrumentation must check capture_content()
before attaching any prompt or answer text to a span.
"""
import atexit
from typing import Optional

from opentelemetry import trace
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from src.config import (
    OTLP_TRACES_ENDPOINT,
    SERVICE_NAME,
    TRACE_CAPTURE_CONTENT,
    TRACING_ENABLED,
    TRACING_EXPORTER,
)

_provider = None   # PaperPilot's own TracerProvider while tracing is on, else None
_stats = None      # _ExportStats wrapping the active exporter
_NOOP_TRACER = trace.NoOpTracer()


class _ExportStats(SpanExporter):
    """Wraps an exporter and counts what it delivered, so failures can't pass silently."""

    def __init__(self, inner: SpanExporter):
        self._inner = inner
        self.exported = 0
        self.failed = 0
        self.last_error: Optional[str] = None

    def export(self, spans):
        try:
            result = self._inner.export(spans)
        except Exception as exc:  # noqa: BLE001 - an exporter crash must count as a failure
            self.failed += len(spans)
            self.last_error = repr(exc)
            return SpanExportResult.FAILURE
        if result == SpanExportResult.SUCCESS:
            self.exported += len(spans)
        else:
            self.failed += len(spans)
            self.last_error = f"exporter returned {result.name}"
        return result

    def shutdown(self):
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def init_tracing(
    service_name: str = SERVICE_NAME,
    *,
    enabled: Optional[bool] = None,
    exporter: Optional[str] = None,
    endpoint: Optional[str] = None,
) -> bool:
    """
    Turn PaperPilot tracing on if it's enabled. Safe to call more than once.
    Returns True when tracing is active, False when it's switched off.

    The keyword arguments override the config values (used by tests and scripts).
    """
    global _provider, _stats
    if _provider is not None:
        return True
    if not (TRACING_ENABLED if enabled is None else enabled):
        return False

    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import (
        BatchSpanProcessor,
        ConsoleSpanExporter,
        SimpleSpanProcessor,
    )

    kind = (TRACING_EXPORTER if exporter is None else exporter).strip().lower()
    provider = TracerProvider(resource=Resource.create({
        "service.name": service_name,
        # Phoenix groups traces into projects by this attribute; other viewers ignore it.
        "openinference.project.name": service_name,
    }))

    if kind == "console":
        _stats = _ExportStats(ConsoleSpanExporter())
        provider.add_span_processor(SimpleSpanProcessor(_stats))
    elif kind == "otlp":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        _stats = _ExportStats(OTLPSpanExporter(endpoint=endpoint or OTLP_TRACES_ENDPOINT))
        provider.add_span_processor(BatchSpanProcessor(_stats))
    elif kind == "none":
        _stats = None  # spans reach only processors added with add_span_processor()
    else:
        raise ValueError(f"Unknown tracing exporter {kind!r} (use 'otlp', 'console' or 'none')")

    _provider = provider
    # Become the global provider only if nobody else has one, so auto-instrumentation
    # libraries (plan 4.0) find it. Never override a host application's provider.
    if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
        trace.set_tracer_provider(provider)
    atexit.register(shutdown_tracing)
    return True


def get_tracer(name: str) -> trace.Tracer:
    """PaperPilot's tracer when tracing is on; a no-op tracer when it's off."""
    if _provider is None:
        return _NOOP_TRACER
    return _provider.get_tracer(name)


def add_span_processor(processor) -> bool:
    """
    Also hand every finished PaperPilot span to `processor` (an OpenTelemetry SpanProcessor),
    e.g. to time steps in-process. Returns False, adding nothing, while tracing is off.
    """
    if _provider is None:
        return False
    _provider.add_span_processor(processor)
    return True


def capture_content() -> bool:
    """Whether spans may include prompt and answer text. Off unless explicitly enabled."""
    return TRACE_CAPTURE_CONTENT


def record_error(span, exc: BaseException) -> None:
    """
    Mark a span as failed with a content-free error event: the exception's type always; its
    message and stack trace only when capture_content() is on, because a message can carry
    query, sub-question or model text (review of Stage B, 4.1). Use instead of span.record_exception.
    """
    import traceback

    attributes = {"exception.type": type(exc).__qualname__}
    if capture_content():
        attributes["exception.message"] = str(exc)
        attributes["exception.stacktrace"] = "".join(traceback.format_exception(exc))
    span.add_event("exception", attributes)
    from opentelemetry.trace import Status, StatusCode
    span.set_status(Status(StatusCode.ERROR, type(exc).__qualname__))


def flush() -> dict:
    """
    Push buffered spans out now and report delivery.
    Returns {"active", "flushed", "exported", "failed", "last_error"}.
    """
    if _provider is None:
        return {"active": False, "flushed": True, "exported": 0, "failed": 0, "last_error": None}
    flushed = _provider.force_flush()
    if _stats is None:  # exporter "none": nothing is sent, so nothing can fail to arrive
        return {"active": True, "flushed": flushed, "exported": 0, "failed": 0, "last_error": None}
    return {
        "active": True,
        "flushed": flushed,
        "exported": _stats.exported,
        "failed": _stats.failed,
        "last_error": _stats.last_error,
    }


def shutdown_tracing() -> None:
    """Flush and stop PaperPilot tracing. Safe to call more than once."""
    global _provider, _stats
    if _provider is not None:
        _provider.shutdown()
    _provider, _stats = None, None
