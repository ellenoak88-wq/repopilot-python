"""Lazy private applications with one durable job dispatcher per web process."""
import asyncio
import os
import time
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from typing import Any

from . import issue_capture, operations, telemetry
from .chat_runs import ChatRuns
from .store import Store
from .workspace import active, schema_name, workspace
from .workspace_db import WorkspaceDB, WorkspacePool


@dataclass
class _Mounted:
    app: Any
    lifespan: Any
    last_used: float
    users: int = 0


class WorkspaceManager:
    """Share exporters, pooled SQL and scheduling while isolating every account's application state."""
    def __init__(self, registry, make_app):
        self.db = registry
        self.make_app = make_app
        self.idle_seconds = max(1, int(os.getenv("REPOPILOT_WORKSPACE_IDLE_SECONDS", "600")))
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.mounted: dict[str, _Mounted] = {}
        self.owners: dict[str, str] = {}
        self.pool = WorkspacePool(registry)
        self.signals = telemetry.configured_signals("repopilot")
        self.runner = None

    def store(self):
        """Open a lazy handle in the current authenticated workspace."""
        return Store(connection=WorkspaceDB(self.pool))

    def register_current(self):
        """Register the newly initialized chat schema of an authenticated request."""
        self.register(active.get())

    def register(self, owner):
        """Mirror existing and future admissions once per account per web process."""
        schema = schema_name(owner)
        if schema not in self.owners:
            self.pool.register(self.db, owner)
            self.owners[schema] = owner

    @asynccontextmanager
    async def use(self, owner):
        """Pin a child through HTTP streaming or a dispatch pass, including cancellation."""
        with workspace(owner):
            async with self.lock:
                entry = self.mounted.get(owner)
                if entry is None:
                    child = self.make_app(self)
                    lifetime = child.router.lifespan_context(child)
                    await lifetime.__aenter__()
                    entry = _Mounted(child, lifetime, time.monotonic())
                    self.mounted[owner] = entry
                entry.users += 1
            try:
                yield entry.app
            finally:
                entry.users -= 1
                entry.last_used = time.monotonic()

    async def evict(self, now):
        """Release idle children without closing active streams, imports, evaluations or index builds."""
        async with self.lock:
            for owner, entry in list(self.mounted.items()):
                if entry.users or entry.app.state.busy() or now - entry.last_used < self.idle_seconds:
                    continue
                self.mounted.pop(owner)
                with workspace(owner):
                    await entry.lifespan.__aexit__(None, None, None)

    async def start(self):
        """Reconcile durable slots once. Recover interrupted work without mounting every offline user."""
        tables = set(tuple(row) for row in self.db.execute(
            "SELECT schemaname,tablename FROM pg_tables WHERE tablename IN "
            "('chat_runs','document_permissions','checklist_attempts')"))
        for owner, in self.db.execute("SELECT owner FROM repopilot_accounts").fetchall():
            owner = str(owner)
            schema = schema_name(owner)
            if (schema, "chat_runs") in tables:
                self.register(owner)
            pending = ((schema, "document_permissions") in tables and self.db.execute(
                f"SELECT 1 FROM {schema}.document_permissions WHERE enabled=1 AND state='queued' LIMIT 1").fetchone())
            interrupted = ((schema, "checklist_attempts") in tables and self.db.execute(
                f"SELECT 1 FROM {schema}.checklist_attempts WHERE outcome='running' LIMIT 1").fetchone())
            if pending or interrupted:
                async with self.use(owner):
                    pass
        self.runner = asyncio.create_task(self._dispatch())

    async def _maintain(self):
        """Sweep retention in small batches even for accounts without an open application."""
        from .server import prune_workspace
        for owner in list(self.owners.values()):
            try:
                with workspace(owner), closing(Store(connection=WorkspaceDB(self.pool), initialize_schema=False)) as store:
                    if store.has_table("operation_events"):
                        if not store.has_table("issue_delivery"):
                            issue_capture.schema(store)
                        prune_workspace(store, ChatRuns(store, initialize=False))
            except Exception as exc:
                operations.event("workspace.prune_failed", system=True, outcome="failed", reason_code=type(exc).__name__)
            await asyncio.sleep(0)

    async def _dispatch(self):
        """Poll the small slot table once per tick and dispatch only accounts holding jobs."""
        cleanup = None
        next_cleanup = 0
        try:
            while True:
                self.wake.clear()
                try:
                    now = time.monotonic()
                    if now >= next_cleanup and (cleanup is None or cleanup.done()):
                        cleanup = asyncio.create_task(self._maintain())
                        next_cleanup = now + 600
                    for schema, in self.db.execute(f"SELECT DISTINCT workspace FROM {self.pool.slots}").fetchall():
                        owner = self.owners.get(schema)
                        if owner:
                            try:
                                async with self.use(owner) as child:
                                    await child.state.dispatch_once()
                            except Exception as exc:
                                operations.event("workspace.dispatch_failed", system=True, outcome="failed",
                                                 reason_code=type(exc).__name__)
                    await self.evict(now)
                except Exception as exc:
                    operations.event("chat.dispatch_failed", system=True, outcome="failed", reason_code=type(exc).__name__)
                try:
                    await asyncio.wait_for(self.wake.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            if cleanup:
                cleanup.cancel()
                await asyncio.gather(cleanup, return_exceptions=True)

    async def close(self):
        """Stop scheduling before shutting down applications, connections and telemetry."""
        if self.runner:
            self.runner.cancel()
            await asyncio.gather(self.runner, return_exceptions=True)
        try:
            for owner, entry in self.mounted.items():
                with workspace(owner):
                    await entry.lifespan.__aexit__(None, None, None)
        finally:
            self.pool.close()
            if self.signals:
                await asyncio.to_thread(self.signals.close)
