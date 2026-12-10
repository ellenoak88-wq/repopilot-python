import httpx
from fastapi import FastAPI
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from starlette.responses import StreamingResponse

from repopilot import telemetry


def streaming_app():
    app = FastAPI()

    @app.post("/api/chat/runs")
    async def stream():
        async def events():
            with telemetry.operation("agent.search_lines"):
                telemetry.record_hits("grep", 2)
                telemetry.record_tokens({"prompt_tokens": 12, "completion_tokens": 3})
                telemetry.record_citations(1)
                try:
                    with telemetry.operation("llm.round"):
                        raise ValueError("private exception message")
                except ValueError:
                    yield telemetry.outgoing_headers().get("traceparent", "off")

        return StreamingResponse(events())

    telemetry.install(app, "test-service")
    return app


async def test_stream_preserves_parent_metrics_and_privacy(monkeypatch):
    spans = InMemorySpanExporter()
    reader = InMemoryMetricReader()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://unused")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://unused")
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda **_: spans)
    monkeypatch.setattr(telemetry, "OTLPMetricExporter", lambda **_: None)
    monkeypatch.setattr(telemetry, "PeriodicExportingMetricReader", lambda *a, **k: reader)
    app = streaming_app()
    tid = "1" * 32
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        response = await client.post("/api/chat/runs?secret=private", content="private question",
            headers={"traceparent": f"00-{tid}-{'2' * 16}-01", "baggage": "secret=private"})
        assert response.headers["x-trace-id"] == tid
        assert response.text.startswith(f"00-{tid}-")
        data = reader.get_metrics_data()
        assert data is not None
        metrics = {m.name: m.data.data_points for resource in data.resource_metrics
                   for scope in resource.scope_metrics for m in scope.metrics}
        assert {(p.attributes or {})["direction"]: getattr(p, "value") for p in metrics["repopilot.llm.tokens"]} == {"input": 12, "output": 3}
        assert any(p.attributes == {"operation": "llm.round", "outcome": "error"} for p in metrics["repopilot.operations"])
        assert getattr(metrics["repopilot.answer.citations"][0], "sum") == 1
        assert getattr(metrics["repopilot.retrieval.results"][0], "sum") == 2
    done = {s.name: s for s in spans.get_finished_spans()}
    root = done["POST /api/chat/runs"]
    search = done["agent.search_lines"]
    failed = done["llm.round"]
    assert root.parent and root.parent.span_id == int("2" * 16, 16)
    assert search.parent == root.context and failed.parent == search.context
    assert failed.status.status_code is StatusCode.ERROR
    assert all(not s.events and "private" not in str(s.attributes) for s in done.values())


async def test_disabled_telemetry(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    app = streaming_app()
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as client:
        response = await client.post("/api/chat/runs")
        assert response.text == "off" and "x-trace-id" not in response.headers


def test_langfuse_only_receives_run_content(monkeypatch):
    """Keep generation content out of Jaeger and correlate the sanitized Langfuse copy."""
    jaeger, langfuse = InMemorySpanExporter(), InMemorySpanExporter()
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://langfuse-web:3000")
    monkeypatch.setenv("LANGFUSE_PROJECT_ID", "fixture")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fixture-secret")
    monkeypatch.setenv("LANGFUSE_CAPTURE_CONTENT", "true")
    monkeypatch.setattr(telemetry, "OTLPSpanExporter", lambda endpoint, **_: jaeger if endpoint == "jaeger" else langfuse)
    signals = telemetry.Signals("test", "jaeger", None)
    try:
        with signals.tracer.start_as_current_span("outside.chat"):
            pass
        carrier = {"traceparent": f"00-{'1' * 32}-{'2' * 16}-01"}
        with telemetry.chat_run(signals, carrier, run_id="run-1", session_id="session-1"):
            with telemetry.observation("llm.round", "generation", {"question": "sample", "api_key": "secret-value"}, "fixture"):
                telemetry.record_tokens({"input_tokens": 10, "output_tokens": 2})
                telemetry.capture("output", {"content": "visible", "reasoning_content": "private-value"})
            telemetry.record_replay("model:0")
    finally:
        signals.close()
    local = {s.name: s for s in langfuse.get_finished_spans()}
    assert set(local) == {"llm.round", "chat.run", "checkpoint.replay"}
    assert local["chat.run"].parent is None
    assert next(s for s in jaeger.get_finished_spans() if s.name == "chat.run").parent is not None
    observed = local["llm.round"]
    assert observed.parent == local["chat.run"].context
    attributes = observed.attributes or {}
    assert attributes["session.id"] == "session-1" and attributes["repopilot.run.id"] == "run-1"
    assert "sample" in str(attributes["langfuse.observation.input"])
    assert "visible" in str(attributes["langfuse.observation.output"])
    assert not any(s in str(attributes) for s in ("secret-value", "private-value"))
    assert all("langfuse.observation.input" not in (s.attributes or {}) for s in jaeger.get_finished_spans())
    assert "langfuse.observation.usage_details" not in (local["checkpoint.replay"].attributes or {})
