"""Opt-in OTLP traces and metrics, scoped to each application lifespan."""
import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Optional
from functools import wraps

from opentelemetry import trace
from opentelemetry.metrics import NoOpMeterProvider
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from .release import app_release

current: ContextVar[Optional["Signals"]] = ContextVar("repopilot_telemetry", default=None)
propagator = TraceContextTextMapPropagator()
ROUTES = frozenset(("/api/repos", "/api/repo", "/api/import", "/api/repo/sync", "/api/chat",
    "/api/chat/stream", "/api/chat/runs", "/api/checklist/generate", "/api/feedback", "/admin/api/feedback"))


class Signals:
    def __init__(self, service, traces_endpoint, metrics_endpoint):
        resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME") or service,
            "service.version": app_release(), "service.instance.id": uuid.uuid4().hex})
        self.traces = None
        self.metrics = None
        self.tracer = trace.NoOpTracerProvider().get_tracer("repopilot")
        if traces_endpoint:
            self.traces = TracerProvider(resource=resource, shutdown_on_exit=False)
            self.traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint, timeout=3)))
            self.tracer = self.traces.get_tracer("repopilot")
        meter = NoOpMeterProvider().get_meter("repopilot")
        if metrics_endpoint:
            reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=metrics_endpoint, timeout=3),
                                                    export_interval_millis=10000)
            buckets = (.005, .025, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300)
            self.metrics = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False,
                views=[View(instrument_name="repopilot.operation.duration",
                            aggregation=ExplicitBucketHistogramAggregation(boundaries=buckets))])
            meter = self.metrics.get_meter("repopilot")
        self.operations = meter.create_counter("repopilot.operations", description="Completed operations by outcome")
        self.duration = meter.create_histogram("repopilot.operation.duration", unit="s")
        self.hits = meter.create_histogram("repopilot.retrieval.results", description="Results per returned retrieval batch")
        self.tokens = meter.create_counter("repopilot.llm.tokens", description="Provider-reported tokens")
        self.evidence = meter.create_histogram("repopilot.answer.citations", description="Distinct cited sources per finished answer")

    def close(self):
        if self.metrics:
            self.metrics.shutdown()
        if self.traces:
            self.traces.shutdown()


def trace_id():
    signals = current.get()
    if signals is None or signals.traces is None:
        return None
    ctx = trace.get_current_span().get_span_context()
    return trace.format_trace_id(ctx.trace_id) if ctx.is_valid and ctx.trace_flags.sampled else None


def outgoing_headers():
    headers = {}
    if current.get():
        propagator.inject(headers)
    return headers


@contextmanager
def operation(name, *, kind=SpanKind.INTERNAL, parent=None, result=None):
    signals = current.get()
    if signals is None:
        yield trace.INVALID_SPAN
        return
    start = time.perf_counter()
    outcome = "ok"
    with signals.tracer.start_as_current_span(name, kind=kind, context=parent,
            record_exception=False, set_status_on_exception=False) as span:
        try:
            yield span
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            outcome = "error"
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(StatusCode.ERROR)
            raise
        finally:
            if outcome == "ok" and result:
                outcome = result["outcome"]
            attrs = {"operation": name, "outcome": outcome}
            span.set_attribute("repopilot.outcome", outcome)
            signals.operations.add(1, attrs)
            signals.duration.record(time.perf_counter()-start, attrs)


def measured(name):
    def decorate(function):
        @wraps(function)
        async def wrapped(*args, **kwargs):
            with operation(name):
                return await function(*args, **kwargs)
        return wrapped
    return decorate


def record_hits(channel, count):
    signals = current.get()
    if signals:
        signals.hits.record(count, {"channel": channel})


def record_tokens(usage):
    signals = current.get()
    if signals:
        for direction, legacy in (("input", "prompt_tokens"), ("output", "completion_tokens")):
            value = usage.get(direction+"_tokens", usage.get(legacy))
            if type(value) is int and value >= 0:
                signals.tokens.add(value, {"direction": direction})


def record_citations(count):
    signals = current.get()
    if signals:
        signals.evidence.record(count)


@contextmanager
def chat_run(signals, carrier):
    token = current.set(signals) if signals is not None else None
    try:
        with operation("chat.run", kind=SpanKind.CONSUMER, parent=propagator.extract(carrier)):
            yield
    finally:
        if token is not None:
            current.reset(token)


class RequestSpans:
    def __init__(self, app, owner):
        self.app = app
        self.owner = owner

    async def __call__(self, scope, receive, send):
        signals = self.owner.state.signals
        if signals is None or scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        if path.startswith("/admin/api/feedback/") and path.rsplit("/", 1)[-1].isdigit():
            path = "/admin/api/feedback/{number}"
        elif path not in ROUTES:
            return await self.app(scope, receive, send)
        method = scope["method"] if scope["method"] in ("GET", "POST") else "OTHER"
        token = current.set(signals)
        try:
            carrier = {k.decode("ascii"): v.decode("latin1") for k,v in scope["headers"] if k == b"traceparent"}
            result = {"outcome": "ok"}
            with operation(method+" "+path, kind=SpanKind.SERVER, parent=propagator.extract(carrier), result=result) as span:
                span.set_attribute("http.route", path)
                span.set_attribute("http.request.method", method)
                async def observed(message):
                    if message["type"] == "http.response.start":
                        status = message["status"]
                        span.set_attribute("http.response.status_code", status)
                        if status >= 400:
                            result["outcome"] = "cancelled" if status == 499 else "error"
                            span.set_status(StatusCode.ERROR)
                        if tid := trace_id():
                            message = {**message, "headers":[*message.get("headers", []), (b"x-trace-id",tid.encode())]}
                    await send(message)
                await self.app(scope, receive, observed)
        finally:
            current.reset(token)


def install(app, service):
    app.state.signals = None
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(owner):
        traces = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        metrics = os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
        signals = Signals(service, traces, metrics) if traces or metrics else None
        owner.state.signals = signals
        try:
            async with previous(owner) as state:
                yield state
        finally:
            owner.state.signals = None
            if signals:
                await asyncio.to_thread(signals.close)

    app.router.lifespan_context = lifespan
    app.add_middleware(RequestSpans, owner=app)
