import json
import logging

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from jobops.telemetry import JsonFormatter, build_tracer_provider, instrument_app, setup_telemetry
from jobops.web.app import create_app


def _record(msg: str, **extra: object) -> logging.LogRecord:
    record = logging.makeLogRecord({"name": "jobops.test", "levelname": "INFO", "msg": msg})
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_outputs_one_json_object() -> None:
    line = JsonFormatter().format(_record("hello %s", user_id=42))
    entry = json.loads(line)
    assert entry["message"] == "hello %s"
    assert entry["level"] == "INFO"
    assert entry["logger"] == "jobops.test"
    assert entry["user_id"] == 42
    assert "timestamp" in entry
    assert "\n" not in line


def test_json_formatter_adds_trace_ids_inside_a_span() -> None:
    provider = build_tracer_provider(InMemorySpanExporter())
    with provider.get_tracer("test").start_as_current_span("work") as span:
        entry = json.loads(JsonFormatter().format(_record("inside")))
    ctx = span.get_span_context()
    assert entry["trace_id"] == format(ctx.trace_id, "032x")
    assert entry["span_id"] == format(ctx.span_id, "016x")


def test_hello_request_creates_a_server_span() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(exporter)
    app = create_app()
    instrument_app(app, provider)

    resp = TestClient(app).get("/hello", params={"name": "alekya"})
    provider.force_flush()

    assert resp.json() == {"message": "hello, alekya"}
    names = [s.name for s in exporter.get_finished_spans()]
    assert "GET /hello" in names


def test_healthz_is_not_traced() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider(exporter)
    app = create_app()
    instrument_app(app, provider)

    TestClient(app).get("/healthz")
    provider.force_flush()

    assert exporter.get_finished_spans() == ()


def test_export_is_off_without_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert setup_telemetry(create_app()) is False
