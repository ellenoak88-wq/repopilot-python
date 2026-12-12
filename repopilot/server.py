"""FastAPI routes matching the original frontend's HTTP/SSE contract."""
import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from collections.abc import AsyncGenerator, Callable

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .chat_answers import ChatAnswers
from .chat_execution import execute_run
from .chat_runs import ACTIVE, ChatRuns, RunCapacity, RunConflict
from .model_resilience import ChatRetry, ModelUnavailable
from .agent import ask_agent
from .release import app_release
from . import operations, telemetry
from .workspace import data_directory
from .feedback_regression import blind_run, freeze
from .feedback_replay import measure
from .feedback import review_authorized, MAX_BYTES, forward_feedback
from .checklist import ChecklistConflict, ChecklistService
from . import issue_capture
from .feed_cache import FeedCache
from .upstream import add_upstream_status
from .update_note import dismiss, session_note
from .session_updates import SessionUpdates
from .discovery import DiscoveryService, DiscoveryUnavailable
from .embeddings import make_embedder
from .hybrid import HybridRetrieval
from .site_access import allowed_request, public_site
from .sections import SectionConflict, SectionService
from .document_index import DocumentIndexes
from .diagram_frame import diagram_frame
from .explorer import search_files, validate_search
from .github import import_github, import_limits, parse_repo
from .models import MODEL_OPTIONS, discover_models, model_config, select_model, valid_model
from .store import Store

ROOT = Path(__file__).resolve().parent.parent
ASSETS = {"/": "index.html", **{f"/{name}": name for name in ("app.js", "execution.js", "trajectory.js", "feedback.js", "style.css", "render.js", "diagrams.js", "sse.js", "reader.js", "model-order.js", "explorer.js", "checklist.js", "discovery.js", "document-index.js", "sections.js", "session-list.js", "session-sync.js", "sidebar.js", "vendor/marked.js", "vendor/purify.js")}}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class SiteAccessMiddleware:
    """Pure ASGI middleware: no response buffering or interference with SSE."""
    def __init__(self, app, port):
        self.app, self.port = app, port
        self.public_host = public_site(os.getenv("PUBLIC_ORIGIN"))

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        ports = {str(self.port), os.getenv("PUBLIC_PORT", str(self.port))}
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")

        async def secure_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                defaults = SECURITY_HEADERS
                if scope["path"] == "/mermaid-frame.html" and message["status"] == 200:
                    defaults = {k: v for k, v in defaults.items() if k != "Content-Security-Policy"}
                message["headers"] = headers + [(k.lower().encode(), v.encode()) for k, v in defaults.items()]
            await send(message)

        if not allowed_request(host, origin, scope["method"], scope["path"], ports, self.public_host):
            return await JSONResponse({"error": "仅允许配置站点的同源访问。"}, status_code=403)(scope, receive, secure_send)
        await self.app(scope, receive, secure_send)


async def disconnected(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


class CancellableStream(StreamingResponse):
    """Release this SSE subscription on disconnect while the durable chat run continues."""
    def __init__(self, content: AsyncGenerator[str, None], release: Callable[[], None], run_id=None):
        self.run_id = run_id
        self.events = content
        super().__init__(content, media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
        self.release = release

    async def __call__(self, scope, receive, send):
        sender = asyncio.create_task(self.stream_response(send))
        watcher = asyncio.create_task(disconnected(receive))
        done = set()
        try:
            done, _ = await asyncio.wait({sender, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if sender in done:
                await sender
        except OSError:
            operations.event("stream.disconnected", identifier=self.run_id, outcome="disconnected")
        finally:
            if watcher in done and sender not in done:
                operations.event("stream.disconnected", identifier=self.run_id, outcome="disconnected")
            sender.cancel()
            watcher.cancel()
            await asyncio.gather(sender, watcher, return_exceptions=True)
            await self.events.aclose()
            self.release()


def create_app(*, store=None, importer=import_github, agent=ask_agent, port=None, discovery_transport=None, embedder=None,
               compaction_transport=None):
    """Create a private multi-account API for PUBLIC_ORIGIN, or a single local workspace."""
    port = port or int(os.getenv("PORT", "3211"))
    if os.getenv("PUBLIC_ORIGIN"):
        from .private_app import private_app
        if store is not None:
            raise ValueError("Private workspaces require an owner-specific store")
        embedder = embedder or make_embedder(str(data_directory()))
        return private_app(lambda manager: _workspace_app(
            importer=importer, agent=agent, port=port, discovery_transport=discovery_transport, embedder=embedder,
            compaction_transport=compaction_transport, manager=manager), port=port)
    return _workspace_app(store=store, importer=importer, agent=agent, port=port, discovery_transport=discovery_transport,
                          embedder=embedder, compaction_transport=compaction_transport)


def prune_workspace(store, runs):
    """Apply the same retention rules to active and offline accounts."""
    runs.prune()
    issue_capture.expire_pending(store)
    with store.db:
        store.db.execute("DELETE FROM operation_events WHERE created<?", (time.time()-30*86400,))


def _workspace_app(*, importer, agent, port, discovery_transport, embedder, compaction_transport,
                   store=None, manager=None):
    """Own the service objects, job handles and dispatcher for a single workspace."""
    owned_store = store is None
    store = store or (manager.store() if manager else Store())
    checklists = ChecklistService(store)
    sections = SectionService(store)
    cache_url = os.getenv("DISCOVERY_REDIS_URL", "").strip()
    cache = FeedCache(cache_url) if cache_url else None
    updates = SessionUpdates(os.getenv("SESSION_REDIS_URL", cache_url).strip())
    discovery = DiscoveryService(store, transport=discovery_transport, cache=cache)
    data_dir = str(data_directory())
    hybrid = HybridRetrieval(store, embedder or make_embedder(data_dir), serena_dir=data_dir)
    documents = DocumentIndexes(hybrid)
    checklist_jobs = {}
    checklist_errors = {}
    jobs, tasks = {}, set()
    runs = ChatRuns(store)
    if manager:
        manager.register_current()
    answers = ChatAnswers(store, documents, agent, compaction_transport)
    broker = os.getenv("CELERY_BROKER_URL", "").strip() if store.postgres else ""
    chat_available = manager.wake if manager else asyncio.Event()
    local_chat_tasks = set()

    async def dispatch_once():
        """Reserve and deliver eligible jobs in this workspace under its owner context."""
        try:
            dispatch_limit = runs.limit if broker else max(0, runs.limit - len(local_chat_tasks))
            if dispatch_limit:
                for run_id, reservation in runs.dispatchable(dispatch_limit):
                    if broker:
                        from .scheduled import enqueue_chat
                        await asyncio.to_thread(enqueue_chat, run_id)
                        runs.delivered(run_id, reservation)
                    else:
                        task = asyncio.create_task(execute_run(
                            runs, answers, updates, run_id, signals=app.state.signals))
                        tasks.add(task)
                        local_chat_tasks.add(task)
                        task.add_done_callback(tasks.discard)
                        task.add_done_callback(local_chat_tasks.discard)
        except Exception as exc:
            operations.event("chat.dispatch_failed", outcome="failed", reason_code=type(exc).__name__)

    async def dispatch_chats():
        """Drive the local single-user installation without the private workspace scheduler."""
        last_prune = 0.0
        while True:
            try:
                tick = asyncio.get_running_loop().time()
                if tick - last_prune >= 600 or not last_prune:
                    prune_workspace(store, runs)
                    last_prune = tick
                await dispatch_once()
            except Exception as exc:
                operations.event("chat.dispatch_failed", outcome="failed", reason_code=type(exc).__name__)
            try:
                await asyncio.wait_for(chat_available.wait(), 1)
            except TimeoutError:
                pass
            chat_available.clear()

    async def generate_import_plan(repo, config):
        try:
            await checklists.generate_model(repo, None, 0, config)
        except ChecklistConflict:
            return
        except ValueError as exc:
            checklist_errors[repo["id"]] = str(exc)
        finally:
            if checklist_jobs.get(repo["id"]) is asyncio.current_task():
                checklist_jobs.pop(repo["id"], None)

    evaluation = None
    if os.getenv("REPOPILOT_ENABLE_EVALUATION") == "1" and (ROOT / "eval/web_evaluation.py").is_file():
        from eval.web_evaluation import Evaluation
        evaluation = Evaluation(store)
    importing_repo: str | None = None

    @asynccontextmanager
    async def lifespan(app):
        with store.db:
            issue_capture.schema(store)
            for oid, in store.db.execute("SELECT operation_id FROM checklist_attempts WHERE outcome='running'").fetchall():
                operations.event("checklist.finished", db=store.db, identifier=oid, outcome="failed", reason_code="process_interrupted")
            store.db.execute("UPDATE checklist_attempts SET outcome='failed' WHERE outcome='running'")
        operations.audit_runtime_settings(store.db)
        operations.event("service.ready", stage="workspace", outcome="success")
        token = telemetry.current.set(app.state.signals)
        try:
            for rid, in store.db.execute("SELECT DISTINCT repo FROM document_permissions").fetchall():
                if existing := store.get(rid):
                    documents.prepare(existing)
                    documents.resume(existing)
            dispatcher = None if manager else asyncio.create_task(dispatch_chats())
        finally:
            telemetry.current.reset(token)
        try:
            yield
        finally:
            if dispatcher:
                dispatcher.cancel()
                await asyncio.gather(dispatcher, return_exceptions=True)
            running = list(tasks)
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        await documents.close()
        if evaluation:
            await evaluation.close()
        await updates.close()
        if cache:
            await cache.close()
        if owned_store:
            store.close()

    app = FastAPI(title="RepoPilot Python", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(SiteAccessMiddleware, port=port)
    app.state.store = store
    app.state.dispatch_once = dispatch_once
    app.state.busy = lambda: bool(tasks or documents.tasks or checklist_jobs or
                                  (evaluation and evaluation.task and not evaluation.task.done()))

    def trim_jobs():
        if len(jobs) >= 30:
            finished = next((key for key, job in jobs.items() if job["state"] != "running"), None)
            if finished:
                del jobs[finished]

    def idle(repo_id):
        """Protect operations on a repository while its import or sync is active."""
        if isinstance(repo_id, str) and importing_repo == repo_id.casefold():
            raise ApiError(409, "此项目正在导入或同步，请稍后重试。其他项目仍可使用。")

    async def body_json(request):
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise ApiError(415, "请发送 JSON。")
        raw = bytearray()
        limit = MAX_BYTES if request.url.path == "/api/feedback" else 20000
        async for part in request.stream():
            if len(raw) + len(part) > limit:
                raise ApiError(413, "请求过大。")
            raw.extend(part)
        try:
            body = json.loads(raw or b"{}")
        except (ValueError, UnicodeError) as e:
            raise ApiError(400, "JSON 格式错误。") from e
        if not isinstance(body, dict):
            raise ApiError(400, "JSON 必须为对象。")
        return body

    def get_repo(value):
        repo = store.get(value) if isinstance(value, str) else None
        if not repo:
            raise ApiError(404, "请先导入或选择仓库。")
        return sections.annotate(repo)

    async def import_job(value, job, model=None):
        """Index a repository and use the importing client's model for its first checklist."""
        with operations.scope(job["id"]):
            return await import_scoped(value, job, model)

    async def import_scoped(value, job, model):
        """Run import and launch its background work under the caller's operation scope."""
        nonlocal importing_repo
        job["operationId"] = job["id"]
        started = time.monotonic()
        stage = "fetch"
        operations.event("import.started", db=store.db, repo_id=operations.object_id(value))
        try:
            existing = next((r for r in store.list() if r["id"].lower() == value.lower()), None)
            options = {"existing": store.files(existing["id"])} if importer is import_github and existing else {}
            with telemetry.operation("import.fetch"):
                result = await importer(value, lambda message, progress: job.update(message=message, progress=int(progress * .65)), **options)
            if existing:
                result = {**result, "meta": {**result["meta"], "id": existing["id"]}}
            operations.event("import.fetched", db=store.db, files=len(result["files"]))
            stage = "persist"
            job.update(message="正在保存项目快照", progress=70)
            with telemetry.operation("import.persist"):
                repo = await store.save_import_repository(result["meta"], result["files"])
            operations.event("import.persisted", db=store.db, revision=repo["sha"], files=len(result["files"]))
            stage = "schedule"
            warnings = []
            plan = checklists.view(repo)["plan"]
            choice = False
            if not plan:
                try:
                    config = select_model(model)
                    choice = not bool(config["key"])
                    if existing and existing.get("indexVersion") != repo["indexVersion"]:
                        if pending := checklist_jobs.pop(repo["id"], None):
                            pending.cancel()
                    if not choice and repo["id"] not in checklist_jobs:
                        checklist_errors.pop(repo["id"], None)
                        task = asyncio.create_task(generate_import_plan(repo, config))
                        checklist_jobs[repo["id"]] = task
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                except ValueError as exc:
                    warnings.append(str(exc))
            documents.prepare(repo)
            job.update(state="done", progress=100, message="导入完成", repo=repo,
                       firstImport=existing is None, checklistChoice=choice, warnings=warnings)
            operations.event("import.finished", db=store.db, outcome="success", duration_ms=int(1000*(time.monotonic()-started)))
        except asyncio.CancelledError:
            operations.event("import.finished", db=store.db, outcome="cancelled", stage=stage)
            raise
        except Exception as e:
            operations.event("import.finished", db=store.db, outcome="failed", stage=stage, reason_code=type(e).__name__)
            job.update(state="error", error=str(e) if isinstance(e, ValueError) else "仓库导入失败，请重试。")
        finally:
            importing_repo = None

    def get_chat_run(repo_id, session_id, run_id):
        run = runs.row(run_id) if isinstance(run_id, str) else None
        if not run or (run["repo"], run["session_id"]) != (repo_id, session_id):
            raise ApiError(404, "此会话的问答任务不存在。")
        return run

    async def control_chat(body):
        row = get_chat_run(body.get("repo"), body.get("sessionId"), body.get("runId"))
        action = body.get("action")
        repo = get_repo(row["repo"])
        if action == "resume":
            idle(repo["id"])
        result = runs.control(row["id"], action, version=repo["indexVersion"])
        if result["state"] == "queued":
            chat_available.set()
        await updates.publish("run:" + row["id"])
        return result

    async def chat(body):
        """Submit a durable investigation, reusing the run ID for idempotent retries."""
        repo = get_repo(body.get("repo"))
        session = store.default_session(repo["id"]) if "sessionId" not in body else (
            store.get_session(repo["id"], body["sessionId"]) if isinstance(body["sessionId"], str) else None)
        if not session:
            raise ApiError(404, "会话不存在或不属于当前仓库。")
        question = body.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise ApiError(400, "请输入 1–2000 字的问题。")
        run_id = body.get("runId")
        try:
            if not isinstance(run_id, str) or str(uuid.UUID(run_id)) != run_id:
                raise ValueError
        except ValueError as error:
            raise ApiError(400, "问答任务编号无效。") from error
        if body.get("mode", "agent") != "agent":
            raise ApiError(400, "当前仅支持模型问答，请更新客户端后重试。")
        if body.get("retrieval", "investigate") != "investigate":
            raise ApiError(400, "当前仅支持项目调查问答。")
        idle(repo["id"])
        config = select_model(body.get("model"), body.get("effort"))
        new_turn = runs.row(run_id) is None
        if new_turn:
            ChatRetry(config, answers.circuits).check_submission()
        frozen = answers.freeze(repo, session["id"], question, config)
        state = runs.start(run_id, repo["id"], session["id"], frozen)
        chat_available.set()
        return JSONResponse(state, status_code=202)

    async def handle_get(request: Request, path: str):
        q = request.query_params
        if path == "/mermaid-frame.html":
            return diagram_frame()
        if evaluation and path == "/retrieval.js":
            return FileResponse(ROOT / "eval/retrieval.js", media_type="text/javascript")
        if path in ASSETS:
            name = ASSETS[path]
            media = "text/javascript" if name.endswith(".js") else "text/css" if name.endswith(".css") else "text/plain" if name.endswith(".txt") else "text/html"
            return FileResponse(ROOT / "public" / name, media_type=media)
        if path == "/api/health":
            store.db.execute("SELECT 1").fetchone()
            return {"status": "ok"}
        if path == "/api/status":
            cfg = model_config()
            options = MODEL_OPTIONS[:]
            if not any(m["id"] == cfg["model"] for m in options):
                options.append({"id": cfg["model"], "label": cfg["model"] + " · 服务端配置", "efforts": []})
            return {"appRelease": app_release(), "privateWorkspace": bool(os.getenv("PUBLIC_ORIGIN")), "modelConfigured": bool(cfg["key"] or cfg["deepseek_key"]), "model": cfg["model"], "models": options, "backend": "python", "importLimits": import_limits()}
        if path == "/api/models":
            return {"models": await discover_models()}
        if path == "/api/repos/search":
            return await discovery.search(q.get("q", ""))
        if path == "/api/discover":
            if q.get("refresh", "0") not in ("0", "1"):
                raise ApiError(400, "刷新参数无效。")
            return await discovery.get(source=q.get("source", "trending"), language=q.get("language", ""),
                                       since=q.get("since", "daily"), topic=q.get("topic", ""), refresh=q.get("refresh") == "1")
        if path == "/api/sections":
            return sections.list()
        if path == "/api/repos":
            return add_upstream_status(store, sections.repositories())
        if evaluation and path in ("/api/evaluation/status", "/api/evaluation/report"):
            repo = get_repo(q.get("repo"))
            if not evaluation.supports(repo):
                raise ApiError(404, "此项目没有配置评测数据集。")
            if path.endswith("/status"):
                return evaluation.status(repo)
            report = evaluation.report(q.get("split", "dev"))
            if not evaluation.has_report(q.get("split", "dev")):
                raise ApiError(404, "还没有已完成的报告。")
            return FileResponse(report, media_type="application/json", filename=report.name)
        if path == "/api/checklist":
            repo = get_repo(q.get("repo"))
            view = checklists.view(repo)
            error = checklist_errors.get(repo["id"])
            if not error and (view.get("lastAttempt") or {}).get("outcome") == "failed":
                error = "上次清单生成失败，可查看操作记录或重试生成。"
            return {**view, "generating": repo["id"] in checklist_jobs, "generationError": error}
        if path == "/api/operations":
            oid = q.get("id", "")
            try:
                if str(uuid.UUID(oid)) != oid:
                    raise ValueError
            except ValueError:
                raise ApiError(400, "操作编号格式无效。")
            entries = operations.timeline(store.db, oid)
            if not entries:
                raise ApiError(404, "当前工作区没有这项操作记录。")
            return {"operationId":oid, "events":entries, "summary":operations.feedback_summary(entries)}
        if path == "/api/document-index":
            repo = get_repo(q.get("repo"))
            documents.prepare(repo)
            return documents.view(repo)
        if path == "/api/search":
            repo = get_repo(q.get("repo"))
            try:
                limit = int(q.get("limit", "20"))
            except ValueError as e:
                raise ApiError(400, "结果数量需为 1–50。") from e
            mode = q.get("mode", "literal")
            query, path_filter = validate_search(q.get("q", ""), mode, q.get("path", ""), limit)
            indexed_files = store.files(repo["id"])
            retrieved = None
            if mode == "hybrid":
                async def document_search(text, count, prefix):
                    return await documents.search(repo, text, count, prefix)
                retrieved = await hybrid.retrieve(repo, store.chunks(repo["id"]), query, 150, path_filter=path_filter,
                    document_search=document_search if documents.managed(repo["id"]) else None)
            result = search_files(indexed_files, query, mode=mode, path_filter=path_filter, limit=limit,
                                  candidates=retrieved["items"] if retrieved else None)
            if retrieved:
                result["retrieval"] = {k: v for k, v in retrieved.items() if k in (
                    "requested", "actual", "warning", "rewrite", "candidateCount", "activeChannels", "priority"
                )}
                result["candidateLimit"] = 150
            return {**result, "repo": repo["id"], "sha": repo["sha"], "partial": repo.get("partial", False)}
        if path == "/api/file":
            repo = get_repo(q.get("repo"))
            file = store.file(repo["id"], q.get("path", ""))
            if not file:
                raise ApiError(404, "该文件不在当前仓库索引中。")
            return {**file, "sha": repo["sha"], "indexVersion": repo["indexVersion"],
                    "demo": repo.get("demo", False), "lines": len(file["content"].split("\n"))}
        if path == "/api/chat/usage":
            repo = get_repo(q.get("repo"))
            session = q.get("session", "")
            if not store.get_session(repo["id"], session):
                raise ApiError(404, "会话不存在。")
            rid = repo["id"]
            result = runs.session_usage(rid, session, q.get("exclude", ""))
            active = runs.active(rid, session)
            result["sessionContext"] = answers.session_context(
                rid, session, q.get("model"), q.get("effort"), json.loads(active["request"]) if active else None)
            return result
        if path == "/api/chat/run/execution":
            run = get_chat_run(q.get("repo"), q.get("session"), q.get("run"))
            if not q.get("step"):
                return {"steps": runs.trajectory.steps(run["id"])}
            try:
                index = int(q["part"]) if "part" in q else None
                offset = int(q.get("offset", "0"))
            except ValueError as error:
                raise ApiError(400, "执行详情页码无效。") from error
            value = runs.trajectory.detail(run["id"], q["step"], index, offset, q.get("ref"))
            if value is None:
                raise ApiError(404, "执行步骤或内容页不存在。")
            return value
        if path == "/api/chat/run/tool":
            run = get_chat_run(q.get("repo"), q.get("session"), q.get("run"))
            number = q.get("round", "")
            if not number.isascii() or not number.isdigit() or len(number) > 3:
                raise ApiError(400, "工具轮次无效。")
            detail = runs.tool_detail(run["id"], int(number), q.get("call", ""))
            if detail is None:
                raise ApiError(404, "没有此工具的详细记录。")
            return detail
        if path == "/api/chat/run/events":
            run = get_chat_run(q.get("repo"), q.get("session"), q.get("run"))
            run_id = run["id"]
            if not run["seq"] and run["state"] not in ACTIVE:
                raise ApiError(404, "此任务的实时记录已过期。")
            try:
                after = int(q.get("after", "0"))
                if not 0 <= after <= run["seq"]:
                    raise ValueError
            except ValueError as error:
                raise ApiError(400, "问答事件游标无效。") from error

            async def events():
                nonlocal after

                def changes():
                    row = runs.row(run_id)
                    if row is None:
                        return [], True
                    batch = runs.events(run_id, after)
                    terminal = row["state"] not in ACTIVE
                    return (batch, terminal) if batch or terminal else None

                while True:
                    result = await updates.wait("run:" + run_id, changes, timeout=10.0, poll=0.5)
                    if result is None:
                        yield ": ping\n\n"
                        continue
                    batch, terminal = result
                    for event in batch:
                        after = event["seq"]
                        yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                    if terminal and not batch:
                        return

            return CancellableStream(events(), lambda: None, run_id)
        if path == "/api/chat/run":
            repo = get_repo(q.get("repo"))
            session_id = q.get("session", "")
            if not store.get_session(repo["id"], session_id):
                raise ApiError(404, "会话不存在。")
            run = (get_chat_run(repo["id"], session_id, q["run"]) if "run" in q
                   else runs.active(repo["id"], session_id))
            return {"run": runs.view(run) if run else None}
        if path.startswith("/api/jobs/"):
            job = jobs.get(path.rsplit("/", 1)[-1])
            if not job:
                raise ApiError(404, "任务不存在。")
            return job
        if path == "/api/repo":
            repo = get_repo(q.get("id"))
            session = store.get_session(repo["id"], q["session"]) if "session" in q else store.default_session(repo["id"])
            if not session:
                raise ApiError(404, "会话不存在或不属于当前仓库。")
            return {"repo": repo, "session": session, "sessions": store.sessions(repo["id"]),
                    "files": [{"path": f["path"], "lines": len(f["content"].split("\n"))} for f in store.files(repo["id"])],
                    **({"evaluation": evaluation.status(repo)} if evaluation else {}), "updateNote": session_note(store, repo, session["id"]),
                    "history": store.history(repo["id"], session["id"]),
                    "interruptedRuns": runs.unfinished_history(repo["id"], session["id"]),
                    "chatRun": runs.view(run) if (run := runs.active(repo["id"], session["id"])) else None}
        if path == "/api/session/update-note":
            repo = get_repo(q.get("repo"))
            sid = q.get("session", "")
            if not store.get_session(repo["id"], sid):
                raise ApiError(404, "会话不存在或不属于当前仓库。")
            return {"note": session_note(store, repo, sid)}
        if path == "/api/sessions/updates":
            repo_id = q.get("repo", "")
            sid = q.get("session", "")
            try:
                revision, after = int(q["revision"]), int(q["after"])
                if not (0 <= revision < 2**63 and 0 <= after < 2**63):
                    raise ValueError
            except (ValueError, KeyError):
                raise ApiError(400, "会话同步游标无效。")

            def changes():
                session = store.get_session(repo_id, sid)
                if not session:
                    raise ApiError(404, "会话不存在或不属于当前仓库。")
                current = session["history_revision"]
                if current == revision:
                    return None
                items, more = store.history_changes(repo_id, sid, after)
                return {"revision": current, "history": items, "more": more}

            reader = asyncio.create_task(updates.wait(sid, changes))
            watcher = asyncio.create_task(disconnected(request.receive))
            try:
                await asyncio.wait({reader, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if not reader.done():
                    return Response(status_code=499)
                result = reader.result()
                headers = {"Cache-Control": "no-store"}
                return JSONResponse(result, headers=headers) if result else Response(status_code=204, headers=headers)
            finally:
                reader.cancel()
                watcher.cancel()
                await asyncio.gather(reader, watcher, return_exceptions=True)
        if path == "/api/sessions":
            repo = get_repo(q.get("repo"))
            return store.sessions(repo["id"])
        raise ApiError(404, "接口不存在。")

    def update_project_data(path, body):
        if path in ("/api/repos/pin", "/api/repos/delete"):
            idle(body.get("repo"))
            repo = get_repo(body.get("repo"))
            if path.endswith("/pin"):
                return sections.pin_repository(repo, body.get("pinned"))
            if runs.active(repo["id"]):
                raise ApiError(409, "请先停止此项目的问答任务。")
            result = sections.delete_repository(repo, body.get("indexVersion"))
            documents.stop_tasks(repo["id"])
            if pending := checklist_jobs.get(repo["id"]):
                pending.cancel()
            checklist_errors.pop(repo["id"], None)
            return result
        if path in ("/api/sections/create", "/api/sections/rename", "/api/sections/delete", "/api/sections/assign"):
            if path.endswith("/create"):
                return JSONResponse(sections.create(body.get("name")), status_code=201)
            if path.endswith("/rename"):
                return sections.rename(body)
            if path.endswith("/delete"):
                return sections.delete(body)
            return sections.assign(body)
        raise ApiError(404, "接口不存在。")

    def update_session(path, body):
        idle(body.get("repo"))
        repo = get_repo(body.get("repo"))
        action = path.rsplit("/", 1)[-1]
        sid, title = body.get("sessionId"), body.get("title")
        if action != "create" and (not isinstance(sid, str) or not store.get_session(repo["id"], sid)):
            raise ApiError(404, "会话不存在。")
        if action in ("create", "rename") and (not isinstance(title, str) or not 1 <= len(title.strip()) <= 80):
            raise ApiError(400, "会话名称需为 1–80 字。")
        if action == "create":
            return JSONResponse(store.create_session(repo["id"], title.strip()), status_code=201)
        if action == "pin":
            store.pin_session(repo["id"], sid, body.get("pinned"))
        elif action == "rename":
            store.rename_session(repo["id"], sid, title.strip())
        else:
            if runs.active(repo["id"], sid):
                raise ApiError(409, "请先停止此会话的问答任务。")
            store.delete_session(repo["id"], sid)
        return {"sessions": store.sessions(repo["id"])}

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def route(request: Request, path: str):
        nonlocal importing_repo
        path = "/" + path
        try:
            if not evaluation and path.startswith("/api/evaluation/"):
                raise ApiError(404, "接口不存在。")
            if request.method == "GET":
                return await handle_get(request, path)
            else:
                body = await body_json(request)
                if path in ("/api/feedback/replay", "/api/feedback/freeze", "/api/feedback/blind-run"):
                    if not review_authorized(request.headers.get("x-review-key")):
                        raise ApiError(403, "评审凭据无效。")
                    if path.endswith("/freeze"):
                        return freeze(store, body)
                    if path.endswith("/blind-run"):
                        return await blind_run(store, body, agent, documents)
                    return await measure(store, body, documents=documents)
                if path == "/api/feedback":
                    try:
                        fields = body.get("attachments")
                        if isinstance(fields, dict) and "operationId" in fields:
                            oid = fields["operationId"]
                            entries = operations.timeline(store.db, oid) if isinstance(oid, str) else []
                            if not entries:
                                # Old completed operations may outlive the diagnostic retention window.
                                known = isinstance(oid, str) and (runs.row(oid) or store.db.execute(
                                    f"SELECT 1 FROM checklists WHERE {store.field('payload','operationId')}=?", (oid,)).fetchone())
                                if not known:
                                    raise ApiError(404, "当前工作区没有这项操作记录。")
                            if "operationSummary" in fields and fields["operationSummary"] != operations.feedback_summary(entries):
                                raise ApiError(409, "操作记录已更新，请重新打开反馈预览。")
                        receipt = await forward_feedback(body)
                        operations.event("feedback.accepted", identifier=(fields or {}).get("operationId"),
                                         feedback_number=receipt["number"], outcome="success")
                        return receipt
                    except ConnectionError as exc:
                        raise ApiError(503, str(exc)) from exc
                if path == "/api/session/update-note/dismiss":
                    repo = get_repo(body.get("repo"))
                    sid = body.get("session")
                    if not isinstance(sid, str) or not store.get_session(repo["id"], sid):
                        raise ApiError(404, "会话不存在或不属于当前仓库。")
                    dismiss(store, repo, sid, body.get("base"), body.get("head"))
                    return {"ok": True}
                if path == "/api/document-index":
                    repo = get_repo(body.get("repo"))
                    if body.get("version") != repo["indexVersion"]:
                        raise ApiError(409, "仓库已同步，请刷新后重试。")
                    documents.prepare(repo)
                    return documents.change(repo, body.get("action"), body.get("kind"))
                if evaluation and path == "/api/evaluation/run":
                    repo = get_repo(body.get("repo"))
                    if not evaluation.supports(repo):
                        raise ApiError(404, "此项目没有配置评测数据集。")
                    try:
                        job = evaluation.start(repo, body.get("split", "dev"), body.get("postSearch", False))
                    except RuntimeError as exc:
                        raise ApiError(409, str(exc)) from exc
                    return JSONResponse(job, status_code=202)
                if path.startswith(("/api/repos/", "/api/sections/")):
                    return update_project_data(path, body)
                if path in ("/api/checklist/generate", "/api/checklist/update"):
                    repo = get_repo(body.get("repo"))
                    if path.endswith("/generate"):
                        mode = body.get("generation", "auto")
                        if mode not in ("auto", "model", "local"):
                            raise ApiError(400, "未知的清单生成方式。")
                        config = select_model(body.get("model") if mode != "local" else None)
                        if mode != "local" and config["key"]:
                            result = await checklists.generate_model(repo, body.get("planId"), body.get("revision"), config)
                        elif mode == "model":
                            raise ApiError(400, "请先在服务端配置模型。")
                        else:
                            result = checklists.generate(repo, body.get("planId"), body.get("revision"))
                        checklist_errors.pop(repo["id"], None)
                        return result
                    return checklists.update(repo, body)
                if path in ("/api/sessions/create", "/api/sessions/rename", "/api/sessions/delete", "/api/sessions/pin"):
                    return update_session(path, body)
                if path in ("/api/import", "/api/repo/sync"):
                    if body.get("model") is not None and not valid_model(body["model"]):
                        raise ApiError(400, "模型 ID 格式无效。")
                    if importing_repo is not None:
                        raise ApiError(409, "已有项目正在导入或同步，请等待完成。")
                    if path.endswith("/sync"):
                        current = get_repo(body.get("repo"))
                        if current.get("demo"):
                            raise ApiError(400, "内置示例无需同步 GitHub。")
                        value = parse_repo(current["id"])
                    else:
                        value = parse_repo(body.get("url"))
                    if runs.active(value, ignore_case=True):
                        raise ApiError(409, "当前项目正在处理任务，请稍后同步。")
                    if "reuseExisting" in body and type(body["reuseExisting"]) is not bool:
                        raise ApiError(400, "复用参数必须为布尔值。")
                    if body.get("reuseExisting"):
                        existing = next((r for r in store.list() if r["id"].lower() == value.lower()), None)
                        if existing:
                            return {"state": "done", "progress": 100, "message": "仓库已导入", "repo": existing}
                    trim_jobs()
                    job = {"id": str(uuid.uuid4()), "state": "running", "progress": 0, "message": "准备导入"}
                    job["operationId"] = job["id"]
                    jobs[job["id"]] = job
                    importing_repo = value.casefold()
                    task = asyncio.create_task(import_job(value, job, body.get("model")))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                    return JSONResponse(job, status_code=202)
                if path == "/api/chat/run/action":
                    return await control_chat(body)
                if path == "/api/chat/runs":
                    return await chat(body)
            raise ApiError(404, "接口不存在。")
        except ApiError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except RunCapacity as e:
            return JSONResponse({"error": str(e)}, status_code=429)
        except ModelUnavailable as e:
            return JSONResponse({"error": str(e)}, status_code=429 if e.limited else 503,
                                headers={"Retry-After": str(e.delay)} if e.delay else {})
        except DiscoveryUnavailable as e:
            return JSONResponse({"error": str(e)}, status_code=503)
        except (ChecklistConflict, SectionConflict, RunConflict) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception as exc:
            operations.event("http.error", outcome="failed", reason_code=type(exc).__name__)
            return JSONResponse({"error": "请求处理失败，请查看服务端日志。"}, status_code=500)

    if manager:
        app.state.signals = manager.signals
        app.add_middleware(telemetry.RequestSpans, owner=app)
    else:
        telemetry.install(app, "repopilot")
    app.add_middleware(operations.RequestIds)
    return app
