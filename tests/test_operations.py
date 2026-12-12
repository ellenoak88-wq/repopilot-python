"""Regression tests for the production diagnostics contract without an external telemetry receiver."""
import json
from contextlib import closing
from uuid import uuid4

import httpx
import pytest

from conftest import DEMO
from repopilot import operations
from repopilot.server import create_app
from repopilot.store import Store


async def test_feedback_uses_original_operation_without_sampling(tmp_path, monkeypatch):
    secret = "example-secret-never-in-logs"
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    records = []
    monkeypatch.setattr(operations.logger, "info", records.append)
    submitted = []
    async def forward(body):
        submitted.append(body)
        return {"number":17}
    monkeypatch.setattr("repopilot.server.forward_feedback", forward)
    with closing(Store(tmp_path / "owner-a.db")) as first, closing(Store(tmp_path / "owner-b.db")) as second:
        repo = first.save_repository(DEMO["meta"], DEMO["files"])
        a, b = [create_app(store=store, port=3211) for store in (first, second)]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=a), base_url="http://localhost:3211") as client:
            created = await client.post("/api/checklist/generate",json={"repo":repo["id"], "revision":0,"generation":"local"})
            plan = created.json()["plan"]
            oid = plan["operationId"]
            response = await client.get("/api/operations",params={"id":oid,"secret":secret})
            assert response.status_code == 200
            item = response.json()["events"][-1]
            assert all("release" not in event for event in json.loads(response.json()["summary"]))
            assert item["request_id"] == created.headers["x-request-id"] != response.headers["x-request-id"]
            assert "trace_id" not in item and item["outcome"] == "success"
            body = {"requestId":str(uuid4()), "category":"checklist", "description":secret,
                    "attachments":{"operationId":oid, "operationSummary":response.json()["summary"]}}
            assert (await client.post("/api/feedback",json=body)).json() == {"number":17}
            assert (await client.post("/api/feedback",json={**body,"attachments":{"operationId":oid,"operationSummary":"forged"}})).status_code == 409
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b), base_url="http://localhost:3211") as client:
            assert (await client.get("/api/operations",params={"id":oid})).status_code == 404
            assert (await client.post("/api/feedback",json=body)).status_code == 404
        assert len(submitted)==1 and secret not in "".join(records)
        assert all(isinstance(json.loads(r),dict) for r in records)


def test_failed_delete_cannot_commit_an_audit_record(tmp_path):
    with closing(Store(tmp_path / "audit.db")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])["id"]
        sid = store.create_session(repo,"private title")["id"]
        store.db.execute("""CREATE TRIGGER reject_log BEFORE INSERT ON operation_events
            BEGIN SELECT RAISE(ABORT,'simulated write failure'); END""")
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError):
            store.delete_session(repo,sid)
        assert store.get_session(repo,sid)
        store.db.execute("DROP TRIGGER reject_log")
        store.delete_session(repo,sid)
        raw = store.db.execute("SELECT payload FROM operation_events").fetchone()[0]
        assert json.loads(raw)["event"]=="audit.session_deleted"
        assert "private title" not in raw


def test_scoped_events_omit_arbitrary_content_and_restore_parent(tmp_path):
    with closing(Store(tmp_path / "events.db")) as store, operations.scope() as parent:
        with operations.scope() as child:
            operations.event("index.finished", db=store.db, outcome="success", chunks=9,
                             question="never log question", tool="bad\nvalue", authorization="private key")
        entry, = operations.timeline(store.db,child)
        assert entry["parent_operation_id"]==parent and operations.operation_id.get()==parent
        assert set(("question","tool","authorization")).isdisjoint(entry)


def test_settings_audit_distinguishes_workspace_from_actor():
    from repopilot.workspace import workspace
    owner = str(uuid4())
    with closing(Store(":memory:")) as store, workspace(owner):
        operations.audit_runtime_settings(store.db)
        event = json.loads(store.db.execute("SELECT payload FROM operation_events").fetchone()[0])
        assert event["actor_type"] == "system" and event["workspace_id"] == owner
        assert "actor_id" not in event


async def test_stale_generation_does_not_replace_last_attempt():
    from repopilot.checklist import ChecklistConflict, ChecklistService
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        service = ChecklistService(store)
        state = service.generate(repo, None, 0)
        with pytest.raises(ChecklistConflict):
            await service.generate_model(repo, None, 0, {})
        assert service.view(repo) == state


async def test_recovered_index_failure_reaches_metrics(monkeypatch):
    import asyncio
    from unittest.mock import MagicMock
    from repopilot import telemetry
    from repopilot.document_index import DocumentIndexes
    from repopilot.hybrid import HybridRetrieval
    from test_hybrid import FakeEmbedder
    async def broken(*args, **kwargs):
        raise ValueError("fixture")
    signals = MagicMock()
    signals.traces = None
    monkeypatch.setattr(HybridRetrieval, "build", broken)
    monkeypatch.setattr(telemetry, "Signals", lambda *args:signals)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://fixture.invalid")
    with closing(Store(":memory:")) as store:
        repo = store.save_repository(DEMO["meta"], DEMO["files"])
        DocumentIndexes.ensure_schema(store.db)
        store.db.execute("INSERT INTO document_permissions VALUES (?,?,?,?,?,?,?)",
                         (repo["id"], "markdown", repo["indexVersion"], "old", 1, 1, "queued"))
        app = create_app(store=store, embedder=FakeEmbedder())
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0)
            signals.business.add.assert_any_call(1, {"event":"index.finished", "outcome":"failed"})
            assert telemetry.current.get() is None

