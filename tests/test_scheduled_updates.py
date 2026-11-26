import httpx
import pytest

from repopilot.server import DEMO
from repopilot.store import Store
from repopilot.upstream import add_upstream_status, check_upstream


@pytest.fixture
def repo_store(tmp_path):
    store = Store(tmp_path / "check.db")
    local = dict(DEMO["meta"], demo=False, sha="a" * 40)
    store.save_repository(local, DEMO["files"])
    yield store, local
    store.close()


async def test_detect_conditional_recheck_failure_and_manual_sync(repo_store):
    store, local = repo_store
    remote = "b" * 40
    replies = [httpx.Response(200, json=[{"sha": remote}], headers={"etag": '"v1"'}),
               httpx.Response(304), httpx.Response(503)]
    def github(request):
        assert request.url.path.endswith("/commits") and request.url.params["per_page"] == "1"
        if len(replies) < 3:
            assert request.headers["If-None-Match"] == '"v1"'
        return replies.pop(0)
    transport = httpx.MockTransport(github)
    for _ in range(2):
        assert await check_upstream(store, local["id"], transport) == "updated"
    with pytest.raises(RuntimeError, match="503"):
        await check_upstream(store, local["id"], transport)
    row, = add_upstream_status(store, store.list())
    assert row["sha"] == local["sha"] and row["upstream"]["available"] and row["upstream"]["error"]
    store.save_repository(dict(local, sha=remote), DEMO["files"])
    assert "upstream" not in add_upstream_status(store, store.list())[0]


async def test_delayed_check_after_sync_and_demo_skip(repo_store):
    store, local = repo_store
    def sync_during_request(request):
        store.save_repository(dict(local, sha="c"*40), DEMO["files"])
        return httpx.Response(200, json=[{"sha": "b"*40}])
    await check_upstream(store, local["id"], httpx.MockTransport(sync_during_request))
    assert "upstream" not in add_upstream_status(store, store.list())[0]
    store.save_repository(DEMO["meta"], DEMO["files"])
    assert await check_upstream(store, local["id"]) == "skipped"

def test_dispatches_only_real_repos_and_previously_used_daily_languages(tmp_path, monkeypatch):
    from repopilot import scheduled
    from repopilot.discovery import DiscoveryService
    import json

    filename = tmp_path / "schedule.db"
    store = Store(filename)
    store.save_repository(DEMO["meta"], DEMO["files"])
    store.save_repository(dict(DEMO["meta"], id="example/project", demo=False), [])
    DiscoveryService(store)
    with store.db:
        for source, language, period in (("trending", "Python", "daily"), ("trending", "Go", "weekly"),
                                          ("popular", "Rust", "daily")):
            store.db.execute("INSERT INTO discovery_cache VALUES (?,?,?)",
                             (json.dumps([source, language, period, ""]), "{}", 0))
    store.close()
    sent = []
    monkeypatch.setattr(scheduled, "Store", lambda **kw: Store(filename, **kw))
    monkeypatch.setattr(scheduled.app, "send_task", lambda name, args, expires: sent.append((name, args)))
    scheduled.enqueue_trending()
    scheduled.enqueue_checks()
    assert sent == [("repopilot.refresh_trending", [""]), ("repopilot.refresh_trending", ["Python"]),
                    ("repopilot.check_repository", ["example/project"])]
