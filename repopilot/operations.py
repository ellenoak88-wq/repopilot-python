"""Correlate production requests, workspace operations and audit records without recording user content."""
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from . import telemetry
from .release import app_release
from .workspace import active

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)
operation_id: ContextVar[str | None] = ContextVar("operation_id", default=None)
_parent: ContextVar[str | None] = ContextVar("operation_parent", default=None)
logger = logging.getLogger("repopilot.business")
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(message)s"))
logger.addHandler(_handler)
logger.setLevel(logging.INFO)
logger.propagate = False

DDL = """CREATE TABLE IF NOT EXISTS operation_events (
    seq {key}, operation_id TEXT NOT NULL, created DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS operation_events_lookup ON operation_events(operation_id,seq);
    CREATE INDEX IF NOT EXISTS operation_events_expiry ON operation_events(created);
    CREATE TABLE IF NOT EXISTS runtime_settings(id INTEGER PRIMARY KEY, digest TEXT NOT NULL);"""

@contextmanager
def scope(identifier=None, *, request=None):
    """Bind one operation to concurrent tasks; optionally restore its originating HTTP request."""
    parent = _parent.set(operation_id.get())
    token = operation_id.set(identifier or str(uuid4()))
    req = request_id.set(request or request_id.get())
    try:
        yield operation_id.get()
    finally:
        request_id.reset(req)
        operation_id.reset(token)
        _parent.reset(parent)


def valid_id(value):
    """Only canonical UUID strings are valid for operation and run lookups."""
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def provider_label(base):
    """Classify known provider hosts without logging credentials, custom URLs or query strings."""
    try:
        host = urlsplit(base).hostname or ""
    except (TypeError, ValueError):
        return "custom"
    return {"api.openai.com":"openai","api.deepseek.com":"deepseek"}.get(host,"custom")


def object_id(value):
    """Produce a stable workspace-specific identifier without disclosing a private repository name."""
    return sha256(f"{active.get() or 'local'}\0{value}".encode()).hexdigest()[:24]


_NUMBERS = frozenset("attempt start_line end_line allowed_start allowed_end duration_ms queue_ms takeover_ms first_output_ms files chunks total failed_tasks fallback_tasks repaired_tasks status tokens feedback_number".split())
_LABELS = frozenset("outcome reason_code stage kind task source repo_id object_id revision model provider tool".split())


def event(name, *, db=None, identifier=None, after_commit=False, system=False, **fields):
    """Persist safe fields. Call publish on the returned entry after commit when after_commit is true."""
    oid = identifier or operation_id.get()
    current = operation_id.get()
    parent = current if identifier and current and current != identifier else _parent.get()
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "event": name,
             "level": "warning" if fields.get("outcome") in ("partial", "failed") or name.endswith("validation_failed") else "info",
             "service": os.getenv("REPOPILOT_LOG_SERVICE", "app"), "environment": os.getenv("REPOPILOT_ENVIRONMENT") or ("production" if os.getenv("PUBLIC_ORIGIN") else "local"),
             "release": app_release(), "operation_id": oid, "request_id": request_id.get(),
             "parent_operation_id": parent, "workspace_id": active.get(), "actor_type": "system" if system else "user" if active.get() else "local",
             "actor_id": None if system else active.get(), "trace_id": telemetry.trace_id()}
    for key, value in fields.items():
        if key in _NUMBERS and type(value) is int:
            entry[key] = value
        elif key in _LABELS and isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}", value):
            entry[key] = value
    payload = json.dumps({k: v for k, v in entry.items() if v is not None}, ensure_ascii=False)
    if db is not None and oid:
        # SQLite fixtures need an explicit commit only outside a caller-owned transaction.
        standalone = isinstance(db, sqlite3.Connection) and not db.in_transaction
        db.execute("INSERT INTO operation_events(operation_id,created,payload) VALUES (?,?,?)", (oid, time.time(), payload))
        if standalone:
            db.commit()
    if not after_commit:
        publish(entry)
    return entry


def publish(entry):
    """Emit a committed event as JSON and update metrics with bounded label values."""
    logger.info(json.dumps({k:v for k,v in entry.items() if v is not None}, ensure_ascii=False))
    signals = telemetry.current.get()
    if signals and hasattr(signals, "business"):
        labels = {"event": entry["event"], "outcome": entry.get("outcome", "ok")}
        signals.business.add(1, labels)
        if "queue_ms" in entry:
            signals.queue_duration.record(entry["queue_ms"] / 1000, {"stage": "chat"})
        if "takeover_ms" in entry:
            signals.takeover_duration.record(entry["takeover_ms"] / 1000)
            signals.takeovers.add(1)


def timeline(db, identifier, limit=64):
    """Return the latest safe milestones in chronological order from this workspace only."""
    rows = db.execute("SELECT payload FROM operation_events WHERE operation_id=? ORDER BY seq DESC LIMIT ?",
                      (identifier, limit)).fetchall()
    return [json.loads(row[0]) for row in reversed(rows)]


def audit_runtime_settings(db):
    """Audit changes to applied non-secret settings using fingerprints; file edits have no web actor."""
    safe = {key:os.getenv(key, "") for key in ("LLM_MODEL","CHAT_MAX_CONCURRENT","LANGFUSE_CAPTURE_CONTENT",
                                                "REPOPILOT_ENABLE_EVALUATION","REPO_MAX_FILES","REPO_MAX_TOTAL_BYTES","REPO_MAX_VECTOR_WINDOWS")}
    fingerprint = sha256(json.dumps(safe, sort_keys=True).encode()).hexdigest()
    with db:
        prior = db.execute("SELECT digest FROM runtime_settings WHERE id=1").fetchone()
        if prior and prior[0] == fingerprint:
            return
        db.execute("INSERT INTO runtime_settings(id,digest) VALUES(1,?) ON CONFLICT(id) DO UPDATE SET digest=excluded.digest",
                   (fingerprint,))
        entry = event("audit.settings_applied", db=db, identifier=str(uuid4()), revision=fingerprint, system=True,
                      stage="changed" if prior else "baseline", outcome="success", after_commit=True)
    publish(entry)


def feedback_summary(entries):
    """Build a bounded, previewable diagnostic attachment without actor or workspace identifiers."""
    allowed = (_NUMBERS | _LABELS | {"timestamp", "event"}) - {"repo_id","object_id"}
    return json.dumps([{k:v for k,v in entry.items() if k in allowed} for entry in entries[-24:]],
                      ensure_ascii=False, indent=1)


class RequestIds:
    """Assign an independent HTTP ID even when tracing is off or the request is rejected."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("repopilot.request_id"):
            return await self.app(scope, receive, send)
        rid = str(uuid4())
        scope = {**scope, "repopilot.request_id":rid}
        token = request_id.set(rid)
        async def respond(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-request-id", rid.encode())]}
                if message["status"] >= 400:
                    event("http.rejected", status=message["status"])
            await send(message)
        try:
            await self.app(scope, receive, respond)
        finally:
            request_id.reset(token)

