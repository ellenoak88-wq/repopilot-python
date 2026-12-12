"""Opt-in OTLP traces and metrics, scoped to each application lifespan."""
import asyncio
import json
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
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

from .release import app_release
from .execution_view import scrub

current: ContextVar[Optional["Signals"]] = ContextVar("repopilot_telemetry", default=None)
propagator = TraceContextTextMapPropagator()
run_scope: ContextVar[tuple[str, str] | None] = ContextVar("repopilot_run_scope", default=None)
ROUTES = frozenset(("/api/repos", "/api/repo", "/api/import", "/api/repo/sync",
    "/api/chat/runs", "/api/checklist/generate", "/api/feedback", "/admin/api/feedback"))


class LangfuseProcessor(BatchSpanProcessor):
    """Export only the worker's chat spans; attach optional content only to the Langfuse export."""
    def on_end(self, span):
        if "repopilot.run.id" not in (span.attributes or {}):
            return
        payload = observation_content.get()
        extra = payload[1] if payload and span.context and payload[0] == span.context.span_id else {}
        # The HTTP producer is exported to Jaeger only. Give Langfuse a visible root for this run.
        if extra or span.name == "chat.run":
            span = ReadableSpan(name=span.name, context=span.context, parent=None if span.name == "chat.run" else span.parent,
                                resource=span.resource, attributes={**(span.attributes or {}), **extra},
                                events=span.events, links=span.links, kind=span.kind, status=span.status,
                                start_time=span.start_time, end_time=span.end_time,
                                instrumentation_scope=span.instrumentation_scope)
        super().on_end(span)


observation_content: ContextVar[tuple[int, dict[str, str]] | None] = ContextVar("langfuse_observation_content", default=None)


def langfuse_enabled():
    """Enable OTLP export only with an explicitly configured host and project credentials."""
    return all(os.getenv(k) for k in ("LANGFUSE_BASE_URL", "LANGFUSE_PROJECT_ID", "LANGFUSE_SECRET_KEY"))


class Signals:
    def __init__(self, service, traces_endpoint, metrics_endpoint):
        resource = Resource.create({"service.name": os.getenv("OTEL_SERVICE_NAME") or service,
            "service.version": app_release(), "service.instance.id": uuid.uuid4().hex})
        self.traces = None
        self.metrics = None
        self.tracer = trace.NoOpTracerProvider().get_tracer("repopilot")
        self.langfuse = langfuse_enabled()
        self.capture = self.langfuse and os.getenv("LANGFUSE_CAPTURE_CONTENT", "false").lower() == "true"
        if traces_endpoint or self.langfuse:
            self.traces = TracerProvider(resource=resource, shutdown_on_exit=False)
            self.tracer = self.traces.get_tracer("repopilot")
        if traces_endpoint and self.traces:
            self.traces.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=traces_endpoint, timeout=3)))
        if self.langfuse and self.traces:
            exporter = OTLPSpanExporter(endpoint=os.environ["LANGFUSE_BASE_URL"].rstrip("/") + "/api/public/otel/v1/traces",
                                        headers={"Authorization": "Bearer " + os.environ["LANGFUSE_SECRET_KEY"],
                                                 "langfuse-project-id": os.environ["LANGFUSE_PROJECT_ID"],
                                                 "x-langfuse-ingestion-version": "4"}, timeout=3)
            self.traces.add_span_processor(LangfuseProcessor(exporter))
        meter = NoOpMeterProvider().get_meter("repopilot")
        if metrics_endpoint:
            reader = PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=metrics_endpoint, timeout=3),
                                                    export_interval_millis=10000)
            buckets = (.005, .025, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120, 300)
            self.metrics = MeterProvider(resource=resource, metric_readers=[reader], shutdown_on_exit=False,
                views=[View(instrument_name="repopilot.operation.duration",
                            aggregation=ExplicitBucketHistogramAggregation(boundaries=buckets)),
                       View(instrument_name="repopilot.chat.queue", aggregation=ExplicitBucketHistogramAggregation(boundaries=buckets))])
            meter = self.metrics.get_meter("repopilot")
        disk_probe = os.getenv("REPOPILOT_DOCKER_DISK_PROBE")
        if disk_probe and metrics_endpoint and service == "repopilot":
            from shutil import disk_usage
            from opentelemetry.metrics import Observation
            def disk_percent(options):
                try:
                    capacity = disk_usage(disk_probe)
                except OSError:
                    return []
                return [Observation(100 * capacity.used / capacity.total)]
            meter.create_observable_gauge("repopilot.docker.disk.percent", callbacks=[disk_percent])
        self.business = meter.create_counter("repopilot.business.events")
        self.queue_duration = meter.create_histogram("repopilot.chat.queue", unit="s")
        self.execution_duration = meter.create_histogram("repopilot.chat.execution", unit="s")
        self.takeover_duration = meter.create_histogram("repopilot.chat.takeover", unit="s")
        self.takeovers = meter.create_counter("repopilot.chat.takeovers")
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
        scope = run_scope.get()
        if scope:
            span.set_attribute("repopilot.run.id", scope[0])
            span.set_attribute("session.id", scope[1])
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
    """Record token counts when the provider supplies usage for a model call."""
    if not isinstance(usage, dict):
        return
    from . import operations
    if operations.operation_id.get():
        from .execution_view import usage_snapshot
        counts = usage_snapshot(usage)
        if counts["reportedRounds"]:
            operations.event("model.usage", tokens=counts["input"] + counts["output"])
    signals = current.get()
    if signals:
        details = {}
        for direction, legacy in (("input", "prompt_tokens"), ("output", "completion_tokens")):
            value = usage.get(direction+"_tokens", usage.get(legacy))
            if type(value) is int and value >= 0:
                signals.tokens.add(value, {"direction": direction})
                details[direction] = value
        if details:
            trace.get_current_span().set_attribute("langfuse.observation.usage_details", json.dumps(details))


def capture(field, value):
    """Attach bounded, scrubbed observation data to the opt-in Langfuse copy of this span."""
    signals = current.get()
    span = trace.get_current_span()
    if not signals or not signals.capture or not run_scope.get() or not span.is_recording():
        return
    sid = span.get_span_context().span_id
    payload = observation_content.get()
    fields = dict(payload[1]) if payload and payload[0] == sid else {}
    text = json.dumps(scrub(value), ensure_ascii=False)
    encoded = (text if len(text) <= 16000 else
        json.dumps({"preview": text[:16000], "truncated": True, "characters": len(text)}, ensure_ascii=False))
    fields["langfuse.observation." + field] = encoded
    if getattr(span, "name", None) == "chat.run":
        fields["langfuse.trace." + field] = encoded
    observation_content.set((sid, fields))


@contextmanager
def observation(name, kind, inputs, model=None, *, provider=None):
    """Trace a real tool or generation inside the current run, scoped to this attempt."""
    from . import operations
    started = time.monotonic()
    outcome = "success"
    token = observation_content.set(None)
    try:
        with operation(name) as span:
            span.set_attribute("langfuse.observation.type", kind)
            if model:
                span.set_attribute("langfuse.observation.model.name", model)
            capture("input", inputs)
            yield span
    except (Exception, asyncio.CancelledError) as exc:
        outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
        raise
    finally:
        if operations.operation_id.get():
            operations.event("tool.finished" if kind == "tool" else "model.finished", tool=name if kind=="tool" else None,
                             model=model, provider=provider, outcome=outcome, duration_ms=int(1000*(time.monotonic()-started)))
        observation_content.reset(token)


def record_replay(name):
    """Identify a reused graph task without reporting another generation or charging tokens."""
    with operation("checkpoint.replay") as span:
        span.set_attribute("repopilot.checkpoint.step", name)
        span.set_attribute("langfuse.observation.type", "event")


def record_citations(count):
    signals = current.get()
    if signals:
        signals.evidence.record(count)


@contextmanager
def chat_run(signals, carrier, *, run_id="", session_id=None):
    """Group worker observations under the submitting trace and the application's chat session."""
    token = current.set(signals) if signals is not None else None
    scope = run_scope.set((run_id, session_id or run_id))
    try:
        with operation("chat.run", kind=SpanKind.CONSUMER, parent=propagator.extract(carrier)) as span:
            span.set_attribute("langfuse.observation.type", "agent")
            span.set_attribute("langfuse.trace.name", "chat.run")
            yield
    finally:
        run_scope.reset(scope)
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
            token = current.set(signals)
            try:
                return await self.app(scope, receive, send)
            finally:
                current.reset(token)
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


def configured_signals(service):
    """Create one exporter set per process-level application if any endpoint is enabled."""
    traces = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    metrics = os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
    return Signals(service, traces, metrics) if traces or metrics or langfuse_enabled() else None


def install(app, service):
    """Manage telemetry for the single-workspace application."""
    app.state.signals = None
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(owner):
        signals = configured_signals(service)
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
