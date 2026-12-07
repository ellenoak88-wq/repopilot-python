"""Celery jobs for durable conversations, feed snapshots and repository checks."""
import asyncio
import json
import os
from contextlib import closing
from functools import lru_cache, wraps

from celery import Celery
from celery.schedules import crontab

from .discovery import DiscoveryService, DiscoveryUnavailable, LANGUAGES
from .embeddings import make_embedder
from .feed_cache import FeedCache
from .database import Postgres
from .store import Store
from .workspace import active, workspace
from .upstream import check_upstream
from .update_note import generate_note


app = Celery("repopilot", broker=os.getenv("CELERY_BROKER_URL", "redis://celery-redis:6379/0"))
app.conf.update(broker_connection_timeout=2, timezone="Asia/Shanghai", task_ignore_result=True, worker_prefetch_multiplier=1,
                task_serializer="json", accept_content=["json"], beat_schedule={
    "hourly-trending": {"task": "repopilot.trending", "schedule": crontab(minute=0)},
    "repository-heads": {"task": "repopilot.check_all", "schedule": crontab(minute=5, hour="*/2")},
})


def _workspace_task(func):
    """Restore the submitting workspace in each worker thread and reject unowned private jobs."""
    @wraps(func)
    def call(*args, owner=None, **kwargs):
        if not owner and os.getenv("REPOPILOT_PRIVATE_WORKSPACES") == "1":
            raise ValueError("Private jobs require a workspace")
        with workspace(owner):
            return func(*args, **kwargs)
    return call


def _each_workspace(func):
    """Run periodic scans for each registered account, preserving single-user deployments."""
    @wraps(func)
    def call():
        if os.getenv("REPOPILOT_PRIVATE_WORKSPACES") != "1":
            return func()
        with closing(Postgres()) as registry:
            owners = registry.execute("SELECT owner FROM repopilot_accounts").fetchall()
        for owner, in owners:
            with workspace(str(owner)):
                func()
    return call


def _send(name, **options):
    """Publish server-side ownership alongside a job's resource identifier."""
    if owner := active.get():
        options["kwargs"] = {"owner": owner}
    return app.send_task(name, **options)


@app.task(name="repopilot.trending")
@_each_workspace
def enqueue_trending():
    with closing(Store(upgrade_existing=False)) as store:
        DiscoveryService(store)
        languages = {""}
        for key, in store.db.execute("SELECT key FROM discovery_cache"):
            source, language, since, _ = json.loads(key)
            if source == "trending" and since == "daily" and language in LANGUAGES:
                languages.add(language)
        for language in sorted(languages):
            _send("repopilot.refresh_trending", args=[language], expires=3500)


@app.task(name="repopilot.refresh_trending", autoretry_for=(RuntimeError, DiscoveryUnavailable), retry_backoff=60,
          retry_kwargs={"max_retries": 2})
@_workspace_task
def refresh_trending(language):
    async def refresh():
        url = os.getenv("DISCOVERY_REDIS_URL")
        cache = FeedCache(url) if url else None
        try:
            with closing(Store(upgrade_existing=False)) as store:
                result = await DiscoveryService(store, cache=cache).get(language=language, refresh=True)
                if result["stale"]:
                    raise RuntimeError(result["warning"])
                return len(result["items"])
        finally:
            if cache:
                await cache.close()
    return asyncio.run(refresh())


@app.task(name="repopilot.check_all")
@_each_workspace
def enqueue_checks():
    with closing(Store(upgrade_existing=False)) as store:
        for repo in store.list():
            if not repo.get("demo"):
                _send("repopilot.check_repository", args=[repo["id"]], expires=7000)


@app.task(name="repopilot.check_repository", rate_limit="20/m")
@_workspace_task
def check_repository(repo_id):
    with closing(Store(upgrade_existing=False)) as store:
        result = asyncio.run(check_upstream(store, repo_id))
        if result == "updated":
            _send("repopilot.update_note", args=[repo_id], expires=7000)
        return result


@app.task(name="repopilot.update_note")
@_workspace_task
def build_update_note(repo_id):
    with closing(Store(upgrade_existing=False)) as store:
        asyncio.run(generate_note(store, repo_id))


@lru_cache(maxsize=1)
def _worker_embedder(data_dir):
    """Reuse the thread-safe local embedding model across chat jobs in this worker process."""
    return make_embedder(data_dir)


def enqueue_chat(run_id):
    """Publish a durable run ID to the isolated chat queue after its database commit."""
    _send("repopilot.run_chat", args=[run_id], queue="chat", retry=False)


@app.task(name="repopilot.run_chat", acks_late=True, reject_on_worker_lost=True)
@_workspace_task
def run_chat(run_id):
    """Execute a leased run with its own event loop, database connection and Redis client per thread."""
    from . import telemetry
    from .agent import ask_agent
    from .auto_wiki import AutoWiki
    from .chat_answers import ChatAnswers
    from .chat_execution import execute_run
    from .chat_runs import ChatRuns
    from .document_index import DocumentIndexes
    from .hybrid import HybridRetrieval
    from .session_updates import SessionUpdates

    async def execute():
        with closing(Store(initialize_schema=False)) as store:
            data_dir = str(store.data_dir)
            hybrid = HybridRetrieval(store, _worker_embedder(os.getenv("DATA_DIR", data_dir)), serena_dir=data_dir)
            answers = ChatAnswers(store, hybrid, DocumentIndexes(hybrid), data_dir, ask_agent)
            updates = SessionUpdates(os.getenv("SESSION_REDIS_URL", "").strip())
            wiki = AutoWiki(store)
            traces = os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
            metrics = os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")
            signals = telemetry.Signals("repopilot-chat-worker", traces, metrics) if traces or metrics else None
            try:
                async def after_save(request, saved):
                    repo = store.get(request["repo"])
                    if repo and repo["indexVersion"] == request["indexVersion"]:
                        wiki.request(repo, saved.get("sources") or [])

                await execute_run(ChatRuns(store, initialize=False), answers, updates, run_id, after_save,
                                  signals=signals)
                await asyncio.gather(*list(wiki.workers.values()), return_exceptions=True)
            finally:
                await wiki.close()
                await updates.close()
                if signals:
                    await asyncio.to_thread(signals.close)

    asyncio.run(execute())
