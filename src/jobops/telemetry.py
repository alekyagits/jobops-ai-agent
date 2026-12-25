"""Structured JSON logging and OpenTelemetry (traces, metrics, logs).

Logs always go to stdout as one JSON object per line, carrying the active trace and
span ids so a log line can be matched to its trace. ``log_context`` adds fields, such as
``run_id`` and ``posting_id``, to every line logged inside it. When ``OTEL_EXPORTER_OTLP_ENDPOINT``
is set (Compose sets it to the otel-lgtm container), traces, metrics and logs are also
exported over OTLP/HTTP.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import sys
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.logging.handler import (  # pyright: ignore[reportMissingTypeStubs]
    LoggingHandler,
)
from opentelemetry.logs import set_logger_provider
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from jobops import __version__

# Fields every LogRecord has; anything else passed via `extra=` is copied into the JSON.
_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}

# These addresses hold a one-time code or token: the one Google sends the browser back to, and
# the links in emails. Keep them out of traces and logs.
SECRET_ADDRESSES = ("/sign-in/google/callback", "/sign-in/activate", "/sign-in/reset")
# Health checks run every few seconds; keep them out of traces too.
EXCLUDED_URLS = ",".join(("healthz", *SECRET_ADDRESSES))


_log_fields: ContextVar[Mapping[str, object] | None] = ContextVar("log_fields", default=None)


@contextmanager
def log_context(**fields: object) -> Generator[None]:
    """Add fields to every line logged inside, also by other modules, tasks and threads."""
    token = _log_fields.set({**(_log_fields.get() or {}), **fields})
    try:
        yield
    finally:
        _log_fields.reset(token)


class ContextFilter(logging.Filter):
    """Put the ``log_context`` fields on a record. A line's own ``extra=`` wins."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in (_log_fields.get() or {}).items():
            if not hasattr(record, key):
                setattr(record, key, value)
        return True


class NoSignInCode(logging.Filter):
    """Cut the query off those addresses in uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        match record.args:
            case (client, method, str(path), *rest) if path.startswith(SECRET_ADDRESSES):
                record.args = (client, method, path.partition("?")[0], *rest)
            case _:
                pass
        return True


_no_sign_in_code = NoSignInCode()  # one object, so that it is added only once


class JsonFormatter(logging.Formatter):
    """Format a log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            entry["trace_id"] = format(ctx.trace_id, "032x")
            entry["span_id"] = format(ctx.span_id, "016x")
        for key, value in vars(record).items():
            if key not in _RESERVED and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(level: str | None = None) -> None:
    """Send all logs, uvicorn's included, to stdout as JSON."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    root = logging.getLogger()
    root.handlers = [h for h in root.handlers if isinstance(h, LoggingHandler)]
    root.addHandler(handler)
    root.setLevel(level or os.environ.get("LOG_LEVEL", "INFO"))
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uv_logger = logging.getLogger(name)
        uv_logger.handlers.clear()
        uv_logger.propagate = True
    logging.getLogger("uvicorn.access").addFilter(_no_sign_in_code)


def build_tracer_provider(
    exporter: SpanExporter, resource: Resource | None = None
) -> TracerProvider:
    """Create a tracer provider that batches spans to ``exporter``."""
    from jobops.posting_trace import PostingIds  # local: it imports this module

    provider = TracerProvider(resource=resource or service_resource(), id_generator=PostingIds())
    provider.add_span_processor(BatchSpanProcessor(exporter))
    return provider


def service_resource() -> Resource:
    """Describe this service to the telemetry backend."""
    return Resource.create(
        {
            SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "jobops"),
            SERVICE_VERSION: __version__,
        }
    )


def instrument_app(
    app: FastAPI,
    tracer_provider: TracerProvider,
    meter_provider: MeterProvider | None = None,
) -> None:
    """Create a span (and request metrics) for every HTTP request."""
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        excluded_urls=EXCLUDED_URLS,
    )


def setup_telemetry(app: FastAPI | None = None) -> bool:
    """Export traces, metrics and logs over OTLP if an endpoint is configured.

    Pass the FastAPI app to also trace every HTTP request; the worker calls it with no
    app. Returns True when exporting is on. The exporters read the standard
    ``OTEL_EXPORTER_OTLP_*`` environment variables themselves.
    """
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    resource = service_resource()

    tracer_provider = build_tracer_provider(OTLPSpanExporter(), resource)
    trace.set_tracer_provider(tracer_provider)

    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
    )
    metrics.set_meter_provider(meter_provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)
    log_handler = LoggingHandler(logger_provider=logger_provider)
    log_handler.addFilter(ContextFilter())
    logging.getLogger().addHandler(log_handler)

    if app is not None:
        instrument_app(app, tracer_provider, meter_provider)

    # Flush anything still buffered when the process exits.
    atexit.register(logger_provider.shutdown)
    atexit.register(meter_provider.shutdown)
    atexit.register(tracer_provider.shutdown)

    return True
