"""FastAPI routes matching the original frontend's HTTP/SSE contract."""
import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from collections.abc import AsyncGenerator, Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse

from .completion import complete, load_index
from .agent import ask_agent
from .release import app_release
from . import telemetry
from .feedback_regression import blind_run, freeze
from .feedback_replay import measure
from .feedback import review_authorized, MAX_BYTES, forward_feedback
from .checklist import ChecklistConflict, ChecklistService
from .feed_cache import FeedCache
from .upstream import add_upstream_status
from .update_note import dismiss, session_note
from .session_updates import SessionUpdates
from .discovery import DiscoveryService, DiscoveryUnavailable
from .embeddings import make_embedder
from .evaluation import Evaluation
from .hybrid import HybridRetrieval
from .gap_retrieval import soft_search
from .conversation import HISTORY_LIMIT, RECENT_TURNS, compact_turn, continuation_state, followup_search_hint, summarize
from .sections import SectionConflict, SectionService
from .document_index import DocumentIndexes
from .explorer import search_files, validate_search
from .github import import_github, import_limits, parse_repo
from .models import MODEL_OPTIONS, discover_models, model_config, select_model
from .store import Store, now
from .wiki import Wiki, WikiConflict
from .auto_wiki import AutoWiki
from .wiki_author import write_articles

ROOT = Path(__file__).resolve().parent.parent
ASSETS = {"/": "index.html", **{f"/{name}": name for name in ("app.js", "feedback.js", "style.css", "render.js", "sse.js", "reader.js", "model-order.js", "explorer.js", "checklist.js", "discovery.js", "retrieval.js", "document-index.js", "wiki.js", "sections.js", "session-list.js", "session-sync.js", "sidebar.js", "vendor/marked.js", "vendor/purify.js")}}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


class ApiError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class LocalOnlyMiddleware:
    """Pure ASGI middleware: no response buffering or interference with SSE."""
    def __init__(self, app, port):
        self.app, self.port = app, port

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        ports = {str(self.port), os.getenv("PUBLIC_PORT", str(self.port))}
        allowed = {f"{host}:{port}" for host in ("localhost", "127.0.0.1") for port in ports}
        host = headers.get(b"host", b"").decode("latin-1")
        origin = headers.get(b"origin", b"").decode("latin-1")

        async def secure_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + [(k.lower().encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
            await send(message)

        if scope["path"] in ("/api/feedback/replay", "/api/feedback/freeze", "/api/feedback/blind-run") and not origin:
            allowed.update(f"host.docker.internal:{p}" for p in ports)
        if host not in allowed or (origin and origin not in {f"http://{h}" for h in allowed}):
            return await JSONResponse({"error": "仅允许本机同源访问。"}, status_code=403)(scope, receive, secure_send)
        await self.app(scope, receive, secure_send)


async def disconnected(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


class CancellableStream(StreamingResponse):
    """Cancel provider even when it is waiting for its first token (ASGI 2.3/2.4)."""
    def __init__(self, content: AsyncGenerator[str, None], release: Callable[[], None]):
        self.events = content
        super().__init__(content, media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})
        self.release = release

    async def __call__(self, scope, receive, send):
        sender = asyncio.create_task(self.stream_response(send))
        watcher = asyncio.create_task(disconnected(receive))
        try:
            done, _ = await asyncio.wait({sender, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if sender in done:
                await sender
        except OSError:
            pass  # Client closed its socket.
        finally:
            sender.cancel()
            watcher.cancel()
            await asyncio.gather(sender, watcher, return_exceptions=True)
            await self.events.aclose()
            self.release()


def create_app(*, store=None, importer=import_github, agent=ask_agent, port=None, discovery_transport=None, embedder=None,
               wiki_author=write_articles, compaction_transport=None):
    port = port or int(os.getenv("PORT", "3211"))
    owned_store = store is None
    store = store or Store()
    checklists = ChecklistService(store)
    wiki = Wiki(store)
    auto_wiki = AutoWiki(store, author=wiki_author)
    sections = SectionService(store)
    cache_url = os.getenv("DISCOVERY_REDIS_URL", "").strip()
    cache = FeedCache(cache_url) if cache_url else None
    updates = SessionUpdates(os.getenv("SESSION_REDIS_URL", cache_url).strip())
    discovery = DiscoveryService(store, transport=discovery_transport, cache=cache)
    data_dir = os.getenv("DATA_DIR", str(ROOT / "data"))
    hybrid = HybridRetrieval(store, embedder or make_embedder(data_dir), serena_dir=data_dir)
    documents = DocumentIndexes(hybrid)
    checklist_jobs = {}
    checklist_errors = {}
    jobs, tasks = {}, set()

    async def generate_import_plan(repo, config):
        try:
            await checklists.generate_model(repo, None, 0, config)
        except (ValueError, ChecklistConflict) as exc:
            checklist_errors[repo["id"]] = str(exc)
        finally:
            if checklist_jobs.get(repo["id"]) is asyncio.current_task():
                checklist_jobs.pop(repo["id"], None)

    evaluation = Evaluation(store)
    foreground_repo: str | None = None
    importing_repo: str | None = None

    @asynccontextmanager
    async def lifespan(app):
        for repo_id, in store.db.execute("SELECT repo FROM wiki_editions WHERE dirty=1").fetchall():
            repo = store.get(repo_id)
            if repo:
                auto_wiki.request(repo)
        for rid, in store.db.execute("SELECT DISTINCT repo FROM document_permissions").fetchall():
            if existing := store.get(rid):
                documents.prepare(existing)
                documents.resume(existing)
        yield
        await documents.close()
        await evaluation.close()
        await auto_wiki.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await updates.close()
        if cache:
            await cache.close()
        if owned_store:
            store.close()

    app = FastAPI(title="RepoPilot Python", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(LocalOnlyMiddleware, port=port)
    app.state.store = store

    def trim_jobs():
        if len(jobs) >= 30:
            finished = next((key for key, job in jobs.items() if job["state"] != "running"), None)
            if finished:
                del jobs[finished]

    def release():
        nonlocal foreground_repo
        foreground_repo = None

    def idle(repo_id=None):
        if isinstance(repo_id, str) and importing_repo == repo_id.casefold():
            raise ApiError(409, "此项目正在导入或同步，请稍后重试。其他项目仍可使用。")
        if foreground_repo is not None:
            raise ApiError(409, "请等待当前任务完成。")

    async def body_json(request):
        if not request.headers.get("content-type", "").startswith("application/json"):
            raise ApiError(415, "请发送 JSON。")
        raw = bytearray()
        limit = MAX_BYTES if request.url.path == "/api/feedback" else (64000 if request.url.path.startswith("/api/wiki/") else 20000)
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

    async def import_job(value, job):
        nonlocal importing_repo
        try:
            existing = next((r for r in store.list() if r["id"].lower() == value.lower()), None)
            options = {"existing": store.files(existing["id"])} if importer is import_github and existing else {}
            with telemetry.operation("import.fetch"):
                result = await importer(value, lambda message, progress: job.update(message=message, progress=int(progress * .65)), **options)
            if existing:
                result = {**result, "meta": {**result["meta"], "id": existing["id"]}}
            job.update(message="正在保存项目快照", progress=70)
            with telemetry.operation("import.persist"):
                repo = await store.save_import_repository(result["meta"], result["files"])
            auto_wiki.request(repo)
            warnings = []
            plan = checklists.view(repo)["plan"]
            choice = False
            if not plan:
                try:
                    config = select_model()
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
        except Exception as e:
            job.update(state="error", error=str(e) if isinstance(e, ValueError) else "仓库导入失败，请重试。")
        finally:
            importing_repo = None

    async def vector_job(repo, job, force, scope):
        try:
            def legacy_allowed():
                if documents.managed(repo["id"]):
                    raise ValueError("项目已改用按类型授权的向量索引。")
            result = await hybrid.build(repo, lambda message, progress: job.update(message=message, progress=progress),
                                        force=force, scope=scope, before_publish=legacy_allowed)
            job.update(state="done", progress=100, message="向量索引已就绪", index=result)
        except Exception as e:
            job.update(state="error", error=str(e) if isinstance(e, ValueError) else "向量索引建立失败，请检查模型下载网络、磁盘空间或服务端日志。")
        finally:
            release()

    async def chat(request, body, streaming):
        nonlocal foreground_repo
        idle(body.get("repo"))
        repo = get_repo(body.get("repo"))
        session = store.default_session(repo["id"]) if "sessionId" not in body else (
            store.get_session(repo["id"], body["sessionId"]) if isinstance(body["sessionId"], str) else None)
        if not session:
            raise ApiError(404, "会话不存在或不属于当前仓库。")
        question = body.get("question")
        if not isinstance(question, str) or not question.strip() or len(question) > 2000:
            raise ApiError(400, "请输入 1–2000 字的问题。")
        if body.get("mode", "agent") != "agent":
            raise ApiError(400, "当前仅支持模型问答，请更新客户端后重试。")
        retrieval_mode = body.get("retrieval", "investigate")
        if retrieval_mode not in ("investigate", "weighted", "hybrid", "bm25"):
            raise ApiError(400, "检索方式无效。")
        managed = documents.managed(repo["id"])
        if managed and retrieval_mode == "weighted":
            raise ApiError(400, "加权全库检索仅供独立评测使用。")
        async def document_search(query, limit=6, path_filter=""):
            return await documents.search(repo, query, limit, path_filter)
        context = store.context_history(repo["id"], session["id"], repo["indexVersion"],
                                        HISTORY_LIMIT)
        summary = summarize(context[:-RECENT_TURNS], question)
        recent = context[-RECENT_TURNS:]
        handoff = continuation_state(context, question)
        config = select_model(body.get("model"), body.get("effort"))
        investigate = retrieval_mode == "investigate"
        indexed_chunks = [] if investigate else store.chunks(repo["id"])

        indexed_files = store.files(repo["id"])
        source_text = {} if investigate else {f["path"]: f["content"] for f in indexed_files}
        symbols = {} if investigate else load_index(data_dir, repo.get("indexVersion"))

        async def retrieve(query, limit):
            previous = ""
            if handoff and query == question:
                previous = followup_search_hint(handoff)
            result = await hybrid.retrieve(repo, indexed_chunks, query, limit, mode=retrieval_mode,
                                           previous_question=previous, intent_query=question if query != question else "",
                                           document_search=document_search if managed else None)
            return complete_sources(result)

        def complete_sources(result):
            if symbols:
                items, added = complete(result["items"], source_text, symbols)
                result = {**result, "items": items, "serenaAddedLines": added}
            return result
        async def gap_retrieve(query, kind):
            items = await asyncio.to_thread(soft_search, indexed_chunks, query, kind)
            return complete_sources(dict(items=items, actual="soft", warning=""))

        kwargs: dict[str, Any] = dict(repo=repo, files=indexed_files, chunks=indexed_chunks, question=question, retriever=retrieve,
                      history=recent, summary=summary, config=config)
        if handoff:
            kwargs["continuation"] = handoff
        if investigate:
            kwargs["investigate"] = True
            if ready := documents.ready(repo):
                kwargs.update(document_search=document_search, document_types=ready)
        elif retrieval_mode != "bm25":
            kwargs["gap_retriever"] = gap_retrieve
        if hints := auto_wiki.hints(repo, question, evidence=os.getenv("REPOPILOT_WIKI_EVIDENCE", "0") == "1"):
            kwargs["wiki_hints"] = hints
        foreground_repo = repo["id"].casefold()

        @telemetry.measured("chat.answer")
        async def answer_turn(on_event=None):
            result = await agent(**kwargs, **({"on_event": on_event} if on_event else {}))
            with telemetry.operation("chat.compact"):
                checkpoint, method = await compact_turn(
                    question, result["answer"], result.get("sources") or [], handoff, config, compaction_transport
                )
            step = {"label": "更新会话状态", "detail": (
                "已由本轮模型压缩，供连续追问使用" if method == "model" else "本轮采用本地提取"
            )}
            if on_event:
                on_event({"type": "step", **step})
            return {**result, "trace": [*result.get("trace", []), step],
                    "continuationState": checkpoint, "continuationStateMethod": method}

        @telemetry.measured("chat.persist")
        async def save(result):
            payload = {"question": question, **result, "createdAt": now(), "appRelease": app_release()}
            if tid := telemetry.trace_id():
                payload["traceId"] = tid
            if summary:
                payload["sessionSummary"] = summary
            saved = store.add_chat(repo["id"], payload, session["id"])
            await updates.publish(session["id"])
            auto_wiki.request(repo, saved.get("sources") or [])
            return saved

        if not streaming:
            task = asyncio.create_task(answer_turn())
            watcher = asyncio.create_task(disconnected(request.receive))
            try:
                done, _ = await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if watcher in done:
                    return Response(status_code=499)
                return JSONResponse(await save(await task))
            finally:
                task.cancel()
                watcher.cancel()
                await asyncio.gather(task, watcher, return_exceptions=True)
                release()

        async def events():
            queue = asyncio.Queue(maxsize=8192)

            def emit(event):
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull as e:
                    raise ValueError("客户端接收过慢，请重试。") from e

            async def produce():
                try:
                    result = await answer_turn(emit)
                    await queue.put({"type": "complete", "result": result})
                except Exception as e:
                    await queue.put({"type": "error", "error": str(e) if isinstance(e, ValueError) else "模型响应处理失败，请重试。"})

            task = asyncio.create_task(produce())
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), 15)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if event["type"] == "complete":
                        await asyncio.sleep(0)  # Let pending disconnect cancellation run before committing.
                        event = {"type": "done", "result": await save(event["result"])}
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                    if event["type"] in ("done", "error"):
                        break
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        return CancellableStream(events(), release)

    async def handle_get(request: Request, path: str):
        q = request.query_params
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
            return {"appRelease": app_release(), "modelConfigured": bool(cfg["key"] or cfg["deepseek_key"]), "model": cfg["model"], "models": options, "backend": "python", "importLimits": import_limits()}
        if path == "/api/models":
            return {"models": await discover_models()}
        if path == "/api/repos/search":
            return await discovery.search(q.get("q", ""))
        if path == "/api/discover":
            if q.get("refresh", "0") not in ("0", "1"):
                raise ApiError(400, "刷新参数无效。")
            return await discovery.get(source=q.get("source", "trending"), language=q.get("language", ""),
                                       since=q.get("since", "daily"), topic=q.get("topic", ""), refresh=q.get("refresh") == "1")
        if path == "/api/wiki/auto":
            repo = get_repo(q.get("repo"))
            auto_wiki.request(repo)
            return auto_wiki.view(repo)
        if path == "/api/wiki":
            return wiki.pages(get_repo(q.get("repo"))["id"])
        if path == "/api/wiki/detail":
            return wiki.detail(get_repo(q.get("repo")), q.get("id"))
        if path == "/api/sections":
            return sections.list()
        if path == "/api/repos":
            return add_upstream_status(store, sections.repositories())
        if path == "/api/retrieval/status":
            repo = get_repo(q.get("repo"))
            scope = q.get("scope", "routed")
            if scope not in ("routed", "full"):
                raise ApiError(400, "不支持的向量索引范围。")
            chunks = store.chunks(repo["id"])
            status = hybrid.status(repo, chunks, scope=scope)
            status["usingFullFallback"] = (scope == "routed" and status["state"] != "ready"
                                           and bool(status["chunkCount"]) and hybrid.status(repo, chunks, scope="full")["state"] == "ready")
            return {**status, "evaluation": evaluation.status(repo)}
        if path in ("/api/evaluation/status", "/api/evaluation/report"):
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
            return {**checklists.view(repo), "generating": repo["id"] in checklist_jobs,
                    "generationError": checklist_errors.get(repo["id"])}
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
            auto_wiki.request(repo)
            return {"repo": repo, "session": session, "sessions": store.sessions(repo["id"]),
                    "files": [{"path": f["path"], "lines": len(f["content"].split("\n"))} for f in store.files(repo["id"])],
                    "evaluation": evaluation.status(repo), "updateNote": session_note(store, repo, session["id"]),
                    "history": store.history(repo["id"], session["id"])}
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
        if path == "/api/wiki/draft":
            return wiki.draft(get_repo(body.get("repo")), body.get("chatId"))
        if path == "/api/wiki/delete":
            return wiki.delete(get_repo(body.get("repo"))["id"], body.get("pageId"), body.get("revision"))
        if path in ("/api/wiki/create", "/api/wiki/merge"):
            idle()
            merge = path.endswith("/merge")
            saved = wiki.save(get_repo(body.get("repo")), body, merge=merge)
            return JSONResponse(saved, status_code=200 if merge else 201)
        if path in ("/api/repos/pin", "/api/repos/delete"):
            idle(body.get("repo"))
            repo = get_repo(body.get("repo"))
            if path.endswith("/pin"):
                return sections.pin_repository(repo, body.get("pinned"))
            result = sections.delete_repository(repo, body.get("indexVersion"))
            documents.stop_tasks(repo["id"])
            if pending := checklist_jobs.get(repo["id"]):
                pending.cancel()
            checklist_errors.pop(repo["id"], None)
            auto_wiki.forget(repo["id"])
            return result
        if path in ("/api/sections/create", "/api/sections/rename", "/api/sections/delete", "/api/sections/assign"):
            idle()
            if path.endswith("/create"):
                return JSONResponse(sections.create(body.get("name")), status_code=201)
            if path.endswith("/rename"):
                return sections.rename(body)
            if path.endswith("/delete"):
                return sections.delete(body)
            return sections.assign(body)
        raise ApiError(404, "接口不存在。")

    def update_session(path, body):
        idle()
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
            store.delete_session(repo["id"], sid)
        return {"sessions": store.sessions(repo["id"])}

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def route(request: Request, path: str):
        nonlocal importing_repo, foreground_repo
        path = "/" + path
        try:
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
                    return await measure(store, body)
                if path == "/api/feedback":
                    try:
                        return await forward_feedback(body)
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
                if path == "/api/evaluation/run":
                    repo = get_repo(body.get("repo"))
                    if not evaluation.supports(repo):
                        raise ApiError(404, "此项目没有配置评测数据集。")
                    try:
                        job = evaluation.start(repo, body.get("split", "dev"), body.get("postSearch", False))
                    except RuntimeError as exc:
                        raise ApiError(409, str(exc)) from exc
                    return JSONResponse(job, status_code=202)
                if path.startswith(("/api/wiki/", "/api/repos/", "/api/sections/")):
                    return update_project_data(path, body)
                if path == "/api/retrieval/build":
                    idle(body.get("repo"))
                    repo = get_repo(body.get("repo"))
                    if documents.managed(repo["id"]):
                        raise ApiError(409, "请在项目的文档索引中管理文件类型。")
                    scope = body.get("scope", "routed")
                    if scope not in ("routed", "full"):
                        raise ApiError(400, "不支持的向量索引范围。")
                    if "force" in body and type(body["force"]) is not bool:
                        raise ApiError(400, "重建参数必须为布尔值。")
                    trim_jobs()
                    job = {"id": str(uuid.uuid4()), "state": "running", "progress": 0, "message": "准备建立向量索引"}
                    jobs[job["id"]] = job
                    foreground_repo = repo["id"].casefold()
                    task = asyncio.create_task(vector_job(repo, job, body.get("force", False), scope))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                    return JSONResponse(job, status_code=202)
                if path in ("/api/checklist/generate", "/api/checklist/update"):
                    repo = get_repo(body.get("repo"))
                    if path.endswith("/generate"):
                        mode = body.get("generation", "auto")
                        if mode not in ("auto", "model", "local"):
                            raise ApiError(400, "未知的清单生成方式。")
                        config = select_model()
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
                    if importing_repo is not None:
                        raise ApiError(409, "已有项目正在导入或同步，请等待完成。")
                    if path.endswith("/sync"):
                        current = get_repo(body.get("repo"))
                        if current.get("demo"):
                            raise ApiError(400, "内置示例无需同步 GitHub。")
                        value = parse_repo(current["id"])
                    else:
                        value = parse_repo(body.get("url"))
                    if foreground_repo == value.casefold():
                        raise ApiError(409, "当前项目正在处理任务，请稍后同步。")
                    if "reuseExisting" in body and type(body["reuseExisting"]) is not bool:
                        raise ApiError(400, "复用参数必须为布尔值。")
                    if body.get("reuseExisting"):
                        existing = next((r for r in store.list() if r["id"].lower() == value.lower()), None)
                        if existing:
                            return {"state": "done", "progress": 100, "message": "仓库已导入", "repo": existing}
                    trim_jobs()
                    job = {"id": str(uuid.uuid4()), "state": "running", "progress": 0, "message": "准备导入"}
                    jobs[job["id"]] = job
                    importing_repo = value.casefold()
                    task = asyncio.create_task(import_job(value, job))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
                    return JSONResponse(job, status_code=202)
                if path in ("/api/chat", "/api/chat/stream"):
                    return await chat(request, body, path.endswith("/stream"))
            raise ApiError(404, "接口不存在。")
        except ApiError as e:
            return JSONResponse({"error": e.message}, status_code=e.status)
        except DiscoveryUnavailable as e:
            return JSONResponse({"error": str(e)}, status_code=503)
        except (ChecklistConflict, SectionConflict, WikiConflict) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except Exception:
            logging.getLogger(__name__).exception("Request failed")
            return JSONResponse({"error": "请求处理失败，请查看服务端日志。"}, status_code=500)

    telemetry.install(app, "repopilot")
    return app
