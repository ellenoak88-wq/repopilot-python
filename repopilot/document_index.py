"""Background document indexes for the single-worker web application."""
import asyncio
import time
from uuid import uuid4
from . import operations
from collections import Counter

from .chunking import CHUNKER_VERSION
from .hybrid import DOCUMENT_TYPES, document_type, index_tables


class DocumentIndexes:
    def __init__(self, engine):
        self.engine = engine
        self.store = engine.store
        self.db = self.store.db
        self.tasks = {}
        self.started_tasks = set()
        self.progress = {}
        self.ensure_schema(self.db)

    @staticmethod
    def ensure_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS document_permissions (
            repo TEXT NOT NULL, kind TEXT NOT NULL, version TEXT NOT NULL, model TEXT NOT NULL,
            files INTEGER NOT NULL, enabled INTEGER NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY(repo,kind))""")

    @property
    def contract(self):
        return f"{self.engine.embedder.identity}:{CHUNKER_VERSION}"

    def managed(self, rid):
        return bool(self.db.execute("SELECT 1 FROM document_permissions WHERE repo=? LIMIT 1", (rid,)).fetchone())

    def prepare(self, repo):
        rid = repo["id"]
        version = repo["indexVersion"]
        model = self.contract
        rows = self.db.execute("SELECT kind,version,model,enabled,state FROM document_permissions WHERE repo=?", (rid,)).fetchall()
        if rows and all(row[1:3] == (version, model) for row in rows):
            return
        old = {row[0]: row for row in rows}
        counts = Counter(document_type(p) for p, in self.db.execute("SELECT path FROM files WHERE repo=?", (rid,)))
        self.stop_tasks(rid)
        with self.db:
            for kind in DOCUMENT_TYPES:
                row = old.get(kind)
                enabled = row[3] if row else int(kind == "markdown")
                state = "cancelled" if row and row[4] == "cancelled" else "queued" if enabled and counts[kind] else "off"
                self.db.execute("""INSERT INTO document_permissions VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(repo,kind) DO UPDATE SET version=excluded.version,model=excluded.model,
                    files=excluded.files,state=excluded.state""", (rid, kind, version, model, counts[kind], enabled, state))
        self.resume(repo)

    def resume(self, repo):
        for kind, in self.db.execute("SELECT kind FROM document_permissions WHERE repo=? AND enabled=1 AND state='queued'", (repo["id"],)).fetchall():
            self.start(repo, kind)

    def start(self, repo, kind):
        """Queue a single background build for the repository and kind, preserving its operation ID."""
        key = repo["id"], kind
        if key in self.tasks:
            return
        oid = str(uuid4())
        self.progress[key] = {"message": "等待构建", "operationId": oid}
        operations.event("index.queued", db=self.db, identifier=oid, kind=kind, repo_id=operations.object_id(key[0]))
        self.tasks[key] = asyncio.create_task(self.build(repo, kind))

    def stop(self, key):
        """Emit cancellation here only if build has not started and cannot log its own exit."""
        task = self.tasks.pop(key, None)
        if task:
            if task not in self.started_tasks:
                progress = self.progress[key]
                operations.event("index.finished", db=self.db, identifier=progress["operationId"],
                                 kind=key[1], outcome="cancelled")
            task.cancel()
        self.progress.pop(key, None)

    def stop_tasks(self, rid):
        for key in set(self.tasks) | set(self.progress):
            if key[0] == rid:
                self.stop(key)

    async def close(self):
        """Cancel and await remaining index jobs before the workspace store closes."""
        pending = list(self.tasks.values())
        for key in list(self.tasks):
            self.stop(key)
        await asyncio.gather(*pending, return_exceptions=True)

    async def build(self, repo, kind):
        """Own terminal events once scheduled, restoring the operation ID assigned by start."""
        rid = repo["id"]
        key = rid, kind
        task = asyncio.current_task()
        progress = self.progress[key]
        self.started_tasks.add(task)
        try:
            with operations.scope(progress["operationId"]):
                return await self._build(repo, kind, key, task, progress)
        finally:
            self.started_tasks.discard(task)

    async def _build(self, repo, kind, key, task, progress):
        """Publish only if the original task, version and index permission remain current."""
        rid = repo["id"]
        started = time.monotonic()
        last_progress = started
        operations.event("index.started", db=self.db, kind=kind)
        def windows(written, total):
            nonlocal last_progress
            progress.update(written=written, total=total)
            if time.monotonic() - last_progress >= 30:
                operations.event("index.progress", chunks=written, total=total, kind=kind)
                last_progress = time.monotonic()
        def guard():
            row = self.db.execute("SELECT enabled,state,version FROM document_permissions WHERE repo=? AND kind=?", key).fetchone()
            if not row or tuple(row) != (1, "queued", repo["indexVersion"]) or self.tasks.get(key) is not task:
                raise asyncio.CancelledError()
        try:
            info = await self.engine.build(repo, lambda message, _: progress.update(message=message), scope=kind,
                on_windows=windows, before_publish=guard)
            guard()
            progress.update(written=info["vectorCount"], total=info["vectorCount"], message="已就绪")
            state = "ready"
        except asyncio.CancelledError:
            operations.event("index.finished", db=self.db, kind=kind, outcome="cancelled")
            raise
        except Exception as exc:
            operations.event("index.error", db=self.db, reason_code=type(exc).__name__, kind=kind)
            progress.update(message=str(exc) if isinstance(exc, ValueError) else "建立失败，请检查模型缓存与服务日志")
            state = "error"
        finally:
            if self.tasks.get(key) is task:
                self.tasks.pop(key)
        with self.db:
            self.db.execute("UPDATE document_permissions SET state=? WHERE repo=? AND kind=? AND version=? AND enabled=1",
                            (state, *key, repo["indexVersion"]))
            operations.event("index.finished", db=self.db, kind=kind, outcome="success" if state=="ready" else "failed",
                             chunks=progress.get("written",0), duration_ms=int((time.monotonic()-started)*1000))

    def view(self, repo):
        rows = self.db.execute("SELECT kind,files,enabled,state FROM document_permissions WHERE repo=? AND files>0 ORDER BY kind", (repo["id"],))
        return {"version": repo["indexVersion"], "types": [
            dict(kind=k, files=n, enabled=bool(e), state=s, **self.progress.get((repo["id"], k), {}))
            for k, n, e, s in rows]}

    def purge(self, rid, scope):
        for table in index_tables(scope):
            self.db.execute(f"DELETE FROM {table} WHERE repo=?", (rid,))

    def change(self, repo, action, kind):
        rid = repo["id"]
        if action not in ("enable", "retry", "cancel", "disable", "clear"):
            raise ValueError("未知的索引操作。")
        if action != "clear" and (not isinstance(kind, str) or kind not in DOCUMENT_TYPES):
            raise ValueError("不支持的文档类型。")
        with self.db:
            for k in DOCUMENT_TYPES if action == "clear" else [kind]:
                key = rid, k
                row = self.db.execute("SELECT enabled,state,files FROM document_permissions WHERE repo=? AND kind=?", key).fetchone()
                if not row or (not row[2] and action != "clear"):
                    raise ValueError("当前仓库没有此类型的文件。")
                if action in ("enable", "retry"):
                    if row[1] in ("queued", "ready"):
                        continue
                    self.db.execute("UPDATE document_permissions SET enabled=1,state='queued' WHERE repo=? AND kind=?", key)
                    self.start(repo, k)
                elif action == "cancel":
                    if row[1] == "queued":
                        self.stop(key)
                        self.db.execute("UPDATE document_permissions SET state='cancelled' WHERE repo=? AND kind=?", key)
                else:
                    self.stop(key)
                    self.purge(rid, k)
                    self.db.execute("UPDATE document_permissions SET enabled=0,state='off' WHERE repo=? AND kind=?", key)
            if action in ("disable", "clear"):
                # Historical mixed indexes cannot safely serve a revoked type.
                for scope in ("full", "routed"):
                    self.purge(rid, scope)
        return self.view(repo)

    def ready(self, repo):
        return [k for k, in self.db.execute("""SELECT kind FROM document_permissions WHERE repo=? AND
            version=? AND model=? AND enabled=1 AND state='ready'""",
            (repo["id"], repo["indexVersion"], self.contract))]

    async def search(self, repo, query, limit=6, path_filter="", *, permitted=None):
        """Search ready kinds, optionally limited to the permissions frozen at submission."""
        hits = []
        kinds = [k for k in self.ready(repo) if permitted is None or k in permitted]
        if not kinds:
            return []
        try:
            vector = await self.engine.embedder.query(query)
        except Exception as exc:
            raise ValueError("文档语义检索暂时不可用，请继续搜索或读取原文。") from exc
        for kind in kinds:
            if kind not in self.ready(repo):
                continue
            try:
                chunks = await self.engine.document_chunks(repo["id"], kind)
                items = await self.engine._vector_candidates(repo, chunks, query, limit, path_filter, scope=kind, query_vector=vector)
            except Exception as exc:
                if kind in self.ready(repo):
                    raise ValueError("文档语义检索暂时不可用，请继续搜索或读取原文。") from exc
                continue
            hits.extend(items)
        allowed = set(self.ready(repo))
        return sorted((item for item in hits if document_type(item["path"]) in allowed),
                      key=lambda c: -c["score"])[:limit]
